---
number: 93
anchor: clientlogflood
title: Every query or ping of a logged-in client writes two info lines with no limit: one connection grows the `pull` log by about 0.5 MB/s
type: Bug
component_line: resource exhaustion · security · minimysql (network_service)
status: open
status_text: Open
priority: Medium
component: minimysql (network_service)
related: PBS-118, PBS-166, PBS-156
reached: Any client that has logged in to the replication source and sends commands in a loop
---
### Summary

Each COM_QUERY and COM_PING writes `net    : parsed "<command>" client command from …` and a `generated … packet` line at `info` (`print_client_command()`, `print_generic()` in `src/minimysql/network_service.cpp`). Nothing counts or limits them per client.

### Reproduction

- `SET @qa_flood = 1` in a loop for 30 s: 2,085 queries a second, 2 lines (224 bytes) per query, 467 KB of log a second.
- COM_PING for 10 s: 3,069 a second, 617 KB/s. 64 KB statements: 10.5 a second, 689 KB/s (each logged whole, PBS-166).
- The rate in the first and the last third of each loop was the same: no throttling. GTID mode gave the same numbers.

### Impact

One connection fills 40-60 GB of log a day, the scale of growth PBS-118 removed for replicated events; several connections multiply it. The disk that holds the log often holds the storage too.

### Expected behaviour

Routine commands from a replica (queries during the handshake, pings) are logged at `debug`, or at `info` at most once per session or per interval, like the repeat adapter does for `fetched EOF`.

### Suggested fix

Log the handshake's queries at `debug`, or wrap them with `logger_repeat_adapter` per session; count commands per session and log a summary when the session ends.

### Tests

Since `dedc322`: `extra/qa/log_hygiene_test.py`, case `log_flood` (limit 64 KiB/s), a known failure of this ticket.

@verified Verified on Linux (Ubuntu 24.04, GCC 14) with MySQL 8.4.8 on the merge of upstream `dd6b598` into `pbt-init` (the QA host, 2026-11-18), harnesses of `pbt-init` @ `dedc322`. One connection at a time; several at once were not tried.
