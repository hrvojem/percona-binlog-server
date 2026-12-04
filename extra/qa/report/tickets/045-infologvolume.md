---
number: 45
anchor: infologvolume
title: At info level `pull` logs every event it streams to every client
type: Improvement
component_line: minimysql (network_service), operations (collector_context)
jira: PBS-118
jira_overview: PBS-118
status: fixed
status_text: Fixed upstream
article_status: Fixed upstream in `dd6b598` (PBS-118, #236)
priority: Medium
component: minimysql (network_service), operations (collector_context, sender)
reached: Any `pull` at the default info log level with replicas or `mysqlbinlog` clients: the log grows with event rate times clients
field_order: Status|Priority|Component|Jira
field.Jira: PBS-118
---
**Update (2026-11-18): fixed upstream.** Upstream `dd6b598` ("PBS-118 bug: Binlog server logs every replicated event at info level", #236) moves the per-event messages of the collector, the sender and the network layer from `info` to `debug` (the event dumps to `trace`), logs an idle replica's `fetched EOF` and `waiting for first binlog in empty storage` once per idle period, writes each client command on one `info` line, and switches `main_config.json` to `info`. Verified on the merge of that commit into `pbt-init` (the QA host, 2026-11-18): `pull_soak_test position/log`, this ticket's known failure, passes in a 15-minute run with churning clients, and nothing else changed in the property tests, MTR (8.0, 8.4, 9.7) or the QA harnesses. Two harnesses that counted the per-event `[end_of_transaction]` lines now run at `debug` level.

### Summary

At the default `info` log level, `pull` writes a line for every binlog event it sends to every connected client (`net : generated binlog event packet for <client>`), a line for every event it receives from the source (`event : write_rows`, `xid`, `table_map` and so on) and several lines per block read for a client (`sender : fetched event block ...`, `parsed event block ...`, `reusing ... carried from previous fetch`). The log therefore grows with the event rate times the number of clients.

### Measurement

`pull_soak_test.py`, 15 minutes: an insert workload of about 2 transactions per second (5 events each), 3 long-lived `mysqlbinlog` clients, 1 replica and a short-lived client every 15 s. The log grew by 17.6 MB, **67 MB per hour**. 163,161 of the lines (89%) were `generated binlog event packet`.

### Impact

A production source writes far more events than this, and a `pull` server typically serves several replicas: the log reaches gigabytes per day at the default level, filling the disk unless rotated aggressively, and the lines that matter (connections, errors, rotations) are buried.

### Expected behaviour

`info` logs per connection and per binlog (a client connected, authenticated, started a dump from a position, switched to the next binlog, disconnected), not per event or per block; the per-event and per-block lines belong at `debug` (or `trace`).

### Tests

`pull_soak_test.py`, case `log`: the log may grow by at most 50 MB per hour; it reports the most frequent message. Listed as a known failure (`pull_soak_test position/log`) until the levels change.

@verified Verified on Linux (Ubuntu 24.04, GCC 14, debug build) against MySQL 8.4.8, on `pbt-init` @ `663c060` (upstream main @ `7cd6e24`).
