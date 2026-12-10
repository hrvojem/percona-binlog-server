---
number: 87
anchor: unboundedtransaction
title: A transaction that never ends is buffered in memory without limit until `fetch` or `pull` dies with `std::bad_alloc`
type: Bug
component_line: resource exhaustion · security · binsrv (storage), binsrv/events (reader_context)
jira: PBS-163
jira_overview: PBS-163
status: open
status_text: Open
priority: Medium
component: binsrv (storage), binsrv/events (reader_context), operations (pull_operation)
related: PBS-114, PBS-134, PBS-69
reached: A compromised source or a man in the middle on an unverified connection (PBS-134); without checkpoint settings, any large binlog from an honest source
---
### Summary

The storage keeps every event of a transaction in its buffer until the transaction ends (`src/binsrv/storage.cpp:150`), and a checkpoint flushes only when a transaction boundary is buffered (`:179-201`, `storage.hpp:186`). Nothing limits the buffer except the 32-bit `transaction_length` a GTID event may declare (`reader_context.cpp:951-956`, `1004-1008`), so a transaction can hold just under 4 GiB before anything is refused.

### Reproduction

1. A proxy between the source and `fetch` sets `transaction_length` of a real GTID event to `0xFFFFFF00` and replays the transaction's 1 MiB WRITE_ROWS event (valid `log_pos` and CRC32) without ever sending the XID.
2. Resident memory grows by 0.87 to 1.07 bytes per byte streamed: 530 MiB after 516 MiB under a 1.5 GiB address-space limit, 1,045 MiB after 1,031 MiB under 3 GiB. Then `std::exception caught: std::bad_alloc`, exit 1. The buffer doubles, so the end comes when it is about a third of the available memory.
3. `checkpoint_size` 1M and `checkpoint_interval` 1s change nothing. The same with `pull`, which exits as a whole, listener included. The release build behaves the same.
4. The storage is untouched and the next run without the proxy completes the copy.

Without any attacker: with no checkpoint settings the whole binlog being received is held the same way (533 MiB of memory for 320 MiB of complete transactions), up to the source's `max_binlog_size` times about 1.8; the README only says checkpointing is "disabled". A single honest 300 MiB transaction peaks at 1.78 times its size (2.07 with encryption) whatever the checkpoint settings, and a single 256 MiB event at about 3 times.

### Impact

- Whoever can play the source ends `fetch` or `pull`, and with `pull` the service to every replica, by sending one transaction that does not end. On a host without a memory limit this is the kernel's OOM killer instead of a clean exit (not tested), and a supervisor that restarts `pull` reconnects into the same stream.
- Capacity planning: memory, not disk, bounds the largest transaction PBS can store, and nothing documents the factor.

### Expected behaviour

Memory use is bounded by a documented setting, whatever the source sends: an unfinished transaction beyond it is spilled to the storage or refused with a clear error.

### Suggested fix

- A configurable maximum transaction size (default well below 4 GiB) checked against the bytes received, not only against the declared length.
- Spill a large unfinished transaction to a temporary object and append it when it completes.
- Document the memory needed without checkpointing, or flush complete transactions by default.

### Tests

Since `0442214`: `extra/qa/resource_exhaustion_test.py` (Wednesdays position, Saturdays gtid; every `binlog_server` under an address-space cap): `unfinished_fetch`, `unfinished_checkpoints`, `unfinished_pull`, `unfinished_pull_dropped` and `complete_no_checkpoints` are known failures of this ticket. Bounded and passing: an event whose header claims 3.5 GiB allocates nothing ahead of the data, a transaction longer than declared is refused at the first extra event, 300 stalled replicas cost about 4 MiB each.

@verified Verified on Linux (Ubuntu 24.04, GCC 14, debug builds: the nightly's of 2026-11-15 and the merge of upstream `4717df9`; harnesses of `pbt-init` @ `0442214`) with MySQL 8.4.8, 2026-11-17. Debug and release builds, position and GTID mode, file storage. Whether the length counter can wrap near 4 GiB is from the code only (`current_transaction_length_` is 32 bits); that needs more than 4 GiB of stream.
