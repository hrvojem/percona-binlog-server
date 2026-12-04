---
number: 96
anchor: telemetrywallclock
title: Telemetry ages its reports by the wall-clock time in their file names: a forward clock jump deletes a report just written, a backward one keeps reports past their history
type: Bug
component_line: binsrv (telemetry)
status: open
status_text: Open
priority: Low
component: binsrv (telemetry)
related: PBS-145, PBS-122
reached: The system clock stepped forward by more than `history_keep_interval` (or backward) while `pull` runs
---
### Summary

Telemetry schedules reports on `steady_clock` but names them by the wall-clock second (`telemetry.cpp:172`), and `clean_old_reports` deletes by the age that name gives. Uptime is measured correctly.

### Reproduction

With `history_keep_interval` 60s, step the clock of binlog_server forward by a day (libfaketime): the report written before the jump is deleted at the next scrape, 10 s after it was written. After a step back by 2 h, the report written before it keeps a name in the "future" until the wall clock catches up, and new reports are named 2 h earlier.

### Impact

Small: with the default 7-day history a forward step must exceed 7 days to delete anything. A report from before a big backward step outlives its history.

### Suggested fix

Age reports by their own content (the uptime and a monotonic sequence number), or keep the newest N reports whatever their names say; document that names are wall-clock times.

### Tests

Since `dedc322`: `extra/qa/clock_test.py`, case `telemetry/wall_fwd_1d` in both modes, a known failure of this ticket.

@verified Verified on Linux (Ubuntu 24.04, GCC 14) with MySQL 8.4.8 on the merge of upstream `dd6b598` into `pbt-init` (the QA host, 2026-11-18), harnesses of `pbt-init` @ `dedc322`. Debug build, faked clock on the binlog_server process only.
