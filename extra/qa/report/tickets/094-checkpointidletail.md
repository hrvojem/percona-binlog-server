---
number: 94
anchor: checkpointidletail
title: With `checkpoint_interval`, the transaction that ends a quiet period is not written until the next event arrives or the source connection times out
type: Bug
component_line: data loss window · binsrv (storage)
jira: PBS-167
jira_overview: PBS-167
status: open
status_text: Open
priority: Medium
component: binsrv (storage)
related: PBS-69, PBS-163
reached: `storage.checkpoint_interval` set (with or without a size), a source that is quiet for longer than the interval, then commits a transaction and goes quiet again
---
### Summary

The interval is evaluated only in `storage::write_event` (`src/binsrv/storage.cpp:179-197`), when an event arrives. After a quiet period, the first event of the next transaction finds the interval expired, flushes what came before it and resets `last_checkpoint_timestamp_`; the transaction's own events, its XID included, arrive milliseconds later and wait in the buffer. Nothing re-evaluates the interval while the source stays quiet.

### Reproduction

1. `pull` with `checkpoint_interval` 10s and no `checkpoint_size`; two transactions, then 12 quiet seconds.
2. Commit a third transaction and wait 15 s: the storage holds 2 transactions, the source 3.
3. The transaction is written when the next event arrives at least 10 s later, at a rotation, at a clean shutdown, or when the source connection hits its read timeout and `pull` reconnects.

### Impact

On a mostly idle source the newest transaction sits only in memory for up to the connection's read timeout, longer than the configured interval; a crash or a kill in that window loses it from the storage. The README describes `checkpoint_interval` as the time after which received data is written permanently. `checkpoint_loss_test.py` did not see it because its workload never pauses.

### Update (2026-11-24): in rewrite mode a ROTATE after the transaction does not help

Seen under the Shadow simulator (`extra/qa/shadow_test.py`, cases `basic` and `quiet`, `checkpoint_interval` 1s, MySQL 8.4.8, the debug build). In GTID mode, which is rewrite mode, the source's last transaction was not in the storage 47 s after `pull` received it. The source's `FLUSH BINARY LOGS` 2 s after it did not change that: `pull` logs `rewrite: encountered rotate event in the rewrite mode - skipping`, and a skipped event never reaches `storage::write_event`, where the interval is evaluated. So in rewrite mode "the next event" has to be one that is written. Only the reconnect after `connection.read_timeout` (60 s) wrote the transaction.

In position mode the same Shadow workload (inserts 2 s apart, then silence) had its last transaction written, also with the simulation stopped 17 s after it. `clock_test.py`'s `checkpoint/idle_tail` still fails in both modes on the QA host in the nightly. Why the simulated position-mode run differs was not investigated.

### Expected behaviour

A complete transaction is written at most `checkpoint_interval` after it was received, whatever comes after it.

### Suggested fix

Also test the interval when a transaction completes, and arm a timer (or use the read timeout of the source connection) to flush a buffered complete transaction when the interval passes without new events.

### Tests

Since `deba47a`: `extra/qa/shadow_test.py`, case `quiet` (Sundays in the nightly, GTID mode), a known failure of this ticket. The other cases end with `FLUSH BINARY LOGS` and run past the read timeout, so this ticket does not hide other defects.

Since `dedc322`: `extra/qa/clock_test.py`, case `checkpoint/idle_tail`, a known failure of this ticket (it needs no faked clock).

@verified Verified on Linux (Ubuntu 24.04, GCC 14) with MySQL 8.4.8 on the merge of upstream `dd6b598` into `pbt-init` (the QA host, 2026-11-18), harnesses of `pbt-init` @ `dedc322`. Position mode with the current case; an earlier version of the case showed the same in GTID mode (the storage one transaction behind). Fetch was not tried.
