---
number: 43
anchor: slowstop
title: With the source idle, `pull` takes up to `connection.read_timeout` to stop after SIGTERM
type: Bug
component_line: operations (pull_operation, collector_context)
jira: PBS-116
jira_overview: PBS-116
status: open
status_text: Open
priority: Medium
component: operations (pull_operation, collector_context)
reached: Stopping `pull` (a service stop, a restart, a host shutdown) while the source writes nothing
field_order: Status|Priority|Component|Jira
field.Jira: PBS-116
---
### Summary

`pull_operation` handles SIGINT / SIGTERM by stopping the listener's `io_context`, but the process only exits after it joins the thread that runs `collector_context::receive_binlog_events()`. That thread waits in a blocking read from the source, which returns when the source sends the next event or when `connection.read_timeout` expires. With an idle source, `pull` therefore keeps running for up to `read_timeout` after the signal. Meanwhile the listener no longer serves anyone, but its client connections stay open until the process exits.

### Reproduction

1. Start `pull` (here with `connection.read_timeout` 60) against a source and let it catch up; keep the source idle.
2. Send SIGTERM. `pull` logs "fetching binlog events loop terminated by signal" and "successfully shut down after receiving a termination signal" and exits 0, but only 52.3 s later (60 s minus the time already spent waiting). With a busy source it exits at once.

### Impact

- A service stop, restart or host shutdown takes up to `read_timeout`. If that is longer than the service manager's stop timeout, `pull` is killed with SIGKILL instead, without the final flush of the storage.
- Replicas and `mysqlbinlog` clients connected to `pull` hang for that time with neither data nor heartbeats, and only see the connection close when the process exits.

### Update (2026-11-24): measured with simulated time

Seen under the [Shadow](https://shadow.github.io) network simulator (`extra/qa/shadow_test.py`, MySQL 8.4.8 source and replica on their own simulated hosts, the nightly's debug build of `pull`, 2026-11-24), case `stop`. The source's last event arrives at 75.5 s (the workload's closing `FLUSH BINARY LOGS`), and `pull` gets SIGTERM at 100 s. It logs `successfully shut down after receiving a termination signal` at 135.48 s: 35.5 s after the signal, exactly when its read of the source reaches `connection.read_timeout` (60 s after the last event). The same in position and GTID mode.

### Expected behaviour

`pull` stops within a second or two of SIGINT / SIGTERM, whatever the source is doing, closes its client connections, flushes the storage and exits 0.

### Suggested fix

Interrupt the blocking read on a signal: for example, shut down the source connection's socket from the signal handler (`mysql_binlog_fetch` then returns an error the collector treats as termination), or read with a short timeout in a loop that checks the termination flag. Close the listener's sessions when its `io_context` is stopped, so clients are told at once. `fetch` may be affected the same way while it waits for the source; not checked.

### Tests

Since the 2026-11-24 Shadow tests: `extra/qa/shadow_test.py`, case `stop` (Wednesdays and Sundays in the nightly, both modes), a known failure of this ticket: it fails when `pull` needs more than 5 s.

- `extra/qa/pull_load_test.py`, case `shutdown`: SIGTERM to `pull` with 30 `mysqlbinlog` clients and two replicas connected, after the workload. `pull` exits 0, but after 14.6 s (ASan build; the rest of the 60 s `read_timeout`), and the clients' connections close only then. The storage is consistent: a `fetch` afterwards resumes to exact copies. The other cases of the harness pass: 30 readers copy 316 binlogs exactly, a reader frozen for 30 s does not hold up the others and catches up, and both replicas match the source.

**Update (2026-12-07):** still present on the merge of `7bf911f`, and it now costs more. Since PBS-165 every start opens a new binlog, so a supervisor that restarts `pull` often pays this delay on every restart. In `restart_churn_test` (300 restarts, source idle at each stop), with `read_timeout` 60, every SIGTERM stop took 63 s and every SIGKILL restart 3 s. With `read_timeout` 5, the SIGTERM stops took a median of 4.8 s and at most 9.3 s.

@verified Verified on Linux (Ubuntu 24.04, GCC 14, debug and ASan builds) against MySQL 8.4.8, on `pbt-init` @ `1b359d7` (upstream main @ `e73a817`): 52.3 s with the source idle, immediate with it busy.
