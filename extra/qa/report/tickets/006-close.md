---
number: 6
anchor: close
title: Closing a binlog in the middle of a transaction leaves stale timestamps in storage
short_title: Closing a binlog mid-transaction leaves stale timestamps
type: Bug
component_line: binsrv/storage
jira: PBS-72
jira_overview: PBS-72
status: open
status_text: Open
priority: Medium
component: binsrv/storage
reached: `pull` / `fetch` reconnecting after the source was killed right after a rotation (reproduced with MySQL 8.4.8)
---
### Summary

`storage::close_binlog()` (`storage.cpp:188`) drops the events of an incomplete transaction (`event_buffer_.clear()`) but not their timestamps: `incomplete_transaction_timestamps_` keeps them. `storage::open_binlog()` asserts that this range is empty (`storage.cpp:122`).

### Behaviour

- Debug builds: `close_binlog()` followed by `open_binlog()` with an incomplete transaction still buffered aborts on the assertion.
- Release builds (`NDEBUG`): the stale timestamps are carried into the next binlog. They are added to the first complete transaction written there and end up in that binlog's metadata.

### Reproduction (release build)

1. Open `binlog.000001` and write one event with timestamp 1000 that is not at a transaction boundary.
2. `close_binlog()`, then open `binlog.000002`.
3. Write one complete transaction with timestamp 5000, then `close_binlog()`.

The record of `binlog.000002` has timestamps `min=1000 max=5000`; expected `min=5000 max=5000`.

### Impact

Originally filed as latent: the collector closes a binlog at a transaction boundary (ROTATE / STOP events) or after calling `discard_incomplete_transaction_events()` on a disconnect (`collector_context.cpp:195`). There is a third caller, see the update below. Wrong binlog timestamp ranges matter because `search_by_timestamp` uses them to pick binlog files.

### Update (2026-10-14): reachable from the collector

`collector_context::process_artificial_rotate_event()` calls `storage_->close_binlog()` directly, without discarding first, when the artificial ROTATE of a reconnect names a different binlog than the one left open (`collector_context.cpp:546`). Events written after the reconnect but before that ROTATE that do not end a transaction stay buffered, and their timestamps are kept.

In position mode, if the source is killed right after a rotation, before it writes a transaction to the new binlog N, PBS reconnects at N:4. The source re-sends N's FORMAT_DESCRIPTION and PREVIOUS_GTIDS events and then, because N has no terminating event, a ROTATE to the binlog N+1 it created at startup. The collector closes N with those two events buffered and opens N+1.

Reproduced end to end (2026-10-14, MySQL 8.4.8, debug build of `pull`, position mode, no checkpointing): `FLUSH BINARY LOGS`, then `kill -9` of `mysqld` one second later, then a restart of `mysqld`. `pull` aborts with exit status 134:

```
binlog_server: .../src/binsrv/storage.cpp:138: binsrv::open_binlog_status binsrv::storage::open_binlog(const binsrv::events::composite_binlog_name&): Assertion `incomplete_transaction_timestamps_.is_empty()' failed.
```

- The next two starts of `pull` ran normally: `binlog.000003` had already been created, so they resume after the bad point. A debug build therefore crashes once per such source crash; it is not stuck.
- The stored `binlog.000002` stays 4 bytes (the binlog magic only), while the source's file has 158 bytes (FORMAT_DESCRIPTION and PREVIOUS_GTIDS, no terminating event).
- A release build does not abort and, per the analysis above, stores the stale timestamps in the next binlog's metadata. Not checked with a release build.

Priority should be reconsidered: the trigger is a source crash at a rotation, not a hypothetical caller. The reproduction script is `~/ws/qa/repro6.sh` on the QA host.

### Update (2026-11-24): reproduced under a network simulator; the release-build effect measured

The source, `pull` and a client were run under the [Shadow](https://shadow.github.io) simulator, each on its own simulated host (`extra/qa/shadow_test.py`, case `crash`). Six rounds of inserts, `FLUSH BINARY LOGS`, `mysqld` killed with SIGKILL, and a new `mysqld` 5 s later. Position mode, no transaction in the new binlog before the kill.

- **Debug build:** `pull` aborts on `storage.cpp:138` (`` Assertion `incomplete_transaction_timestamps_.is_empty()' failed ``) right after the log lines `reused already open binlog file: binlog.000002`, `format_description`, `previous_gtids_log`, `rotate (artificial)`, `closed binlog file left open: binlog.000002`. That happened for every kill after the rotation: kill times from 1 s to 33 s after it, seeds 1 to 4 and 329 to 331. A kill before the rotation does not trigger it.
- **Release build (not checked before):** no abort, and the stale timestamp lands in the next binlog. `binlog.000003.json` records `min_timestamp` 00:00:27, the creation time of the killed source's `binlog.000002`, while the first event of `binlog.000003` is at 00:00:45 and its first transaction at 00:00:50. `search_by_timestamp` therefore takes `binlog.000003` to cover 18 seconds it holds nothing from.
- `binlog.000002` is stored as the 4-byte magic while the source's file has 198 bytes (FORMAT_DESCRIPTION and PREVIOUS_GTIDS), as in the run of 2026-10-14.
- In GTID mode, which is always rewrite mode since `4717df9`, the same kill stores every transaction and nothing aborts: the ticket is position-mode only now.

### Suggested fix

Make `close_binlog()` leave no incomplete-transaction state behind: clear `incomplete_transaction_timestamps_` (and reset `incomplete_transaction_last_sequence_number_` to `ready_to_flush_last_sequence_number_`), as `discard_incomplete_transaction_events()` does. Alternatively, document and enforce that callers must discard first.

### Tests

Since `deba47a`: `extra/qa/shadow_test.py`, case `crash` (Wednesdays in the nightly, position mode, debug build, the day of the year as the seed), a known failure of this ticket. It checks the abort, and with a release build `extra/qa/shadow/check_binlog_timestamps.py` reports the recorded range that reaches outside the binlog's events.

`tests/storage_property_test.cpp` (`StorageMatchesModel`) found it by rotating a binlog while a transaction was incomplete. That test discards before rotating, to stay usable for its other checks.

Added 2026-10-14: `StorageClosingMidTransactionDropsIt` adds a `close_mid_transaction` operation (close and open the next binlog without discarding, as `process_artificial_rotate_event()` does) and checks every binlog and record against the model. It aborts on its first runs with `storage.cpp:138: ... Assertion 'incomplete_transaction_timestamps_.is_empty()' failed`.

@verified Verified with a standalone program linking the project's storage code, with `storage.cpp` built with `NDEBUG` (Homebrew LLVM 21). `close_binlog()` is unchanged on upstream main @ `ee82afa`.
