---
number: 103
anchor: semisyncprobe
title: Replicas with semi-synchronous replication enabled cannot replicate from `pull`: the listener answers the semisync probe with a syntax error
type: Bug
component_line: minimysql (network_service)
jira: PBS-185
jira_overview: PBS-185
status: open
status_text: Open
priority: Medium
component: minimysql (network_service, connection_context)
related: PBS-103, [[97]]
reached: A MySQL replica of `pull` with `rpl_semi_sync_replica_enabled=1`
---
### Summary

A replica with the semisync replica plugin enabled (`rpl_semi_sync_replica_enabled=1`, which is common on servers that may be promoted) asks its source `SELECT @@global.rpl_semi_sync_source_enabled` before every dump. MySQL 8.0 replicas ask for `rpl_semi_sync_master_enabled`.

A MySQL source without the semisync source plugin answers ER 1193 "Unknown system variable", and the plugin falls back to asynchronous replication: "Source server does not support semi-sync, fallback to asynchronous replication". The `pull` listener answers every statement it does not know with ER 1064 "Syntax error" (`src/minimysql/network_service.cpp:1121`, `connection_context.cpp:473`). The plugin treats that as a failure and cancels the dump, so the replica reconnects and fails again forever. It never receives an event.

### Steps to reproduce

1. Run `pull` in position mode against MySQL 8.4.8 with some data.
2. On a MySQL 8.4.8 replica: `INSTALL PLUGIN rpl_semi_sync_replica SONAME 'semisync_replica.so'; SET GLOBAL rpl_semi_sync_replica_enabled = 1;`, then `CHANGE REPLICATION SOURCE TO` the `pull` listener, and `START REPLICA`.
3. The replica's error log repeats every `SOURCE_CONNECT_RETRY` seconds:
  ```
  [ERROR] [MY-011183] [Repl] Plugin semisync reported: 'Execution failed on source: SELECT @@global.rpl_semi_sync_source_enabled; error 1064'
  [ERROR] [MY-010207] [Repl] Run function 'before_request_transmit' in plugin 'rpl_semi_sync_replica' failed
  [ERROR] [MY-010566] [Repl] Failed on request_dump() for channel ''
  ```
  After 120 s it holds none of the source's rows.

Controls on the same hosts: the same replica without the plugin replicates from `pull`, and the same replica with the plugin replicates from the MySQL source directly (after the fallback message).

### Impact

Any replica set up for semi-synchronous replication cannot use `pull` as its source. Nothing in `SHOW REPLICA STATUS` explains why: the I/O thread shows no error number while it retries. The workaround is to disable `rpl_semi_sync_replica_enabled` on the replica.

### Expected behaviour

Answer `SELECT @@global.rpl_semi_sync_source_enabled` and `SELECT @@global.rpl_semi_sync_master_enabled` with ER 1193 (`ER_UNKNOWN_SYSTEM_VARIABLE`, SQLSTATE HY000), as a MySQL server without the semisync source plugin does. More generally, answer a `SELECT @@<variable>` that the listener does not emulate with ER 1193 rather than a syntax error.

### Tests

`extra/qa/listener_differential_test.py`, case `statements_replica`, sends the same statements to the listener and to a MySQL 8.4.8 source and compares the replies (not in the nightly yet). It shows the 1064 for both variable names, and for `SET @rpl_semi_sync_replica = 1, @rpl_semi_sync_slave = 1`, which MySQL answers with OK. The end-to-end check with a semisync replica was a one-off script built on `pull_replica_test.py`.

@verified Reproduced on 2026-12-04 with a debug build of `pbt-init` at `7532ed4`, MySQL 8.4.8 as source and replica.
