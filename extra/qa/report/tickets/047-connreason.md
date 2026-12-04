---
number: 47
anchor: connreason
title: When `fetch` or `pull` cannot connect to the source, the log does not say why
type: Improvement
component_line: operations (collector_context)
jira: PBS-121
jira_overview: PBS-121
status: open
status_text: Open
priority: Medium
component: operations (collector_context)
reached: Any failed connection to the MySQL source: a wrong password, an unreachable host, a TLS verification failure
---
### Summary

`collector_context::open_connection_and_switch_to_replication()` catches the `easymysql::core_error` of a failed connection and logs a fixed message, `unable to establish connection to mysql server`, dropping the exception's text, which carries the MySQL client library's error. Whatever the cause, the log shows the same two lines (the second is `fetching binlog events loop did not reach EOF`).

### Reproduction

1. Configure `connection.password` with a wrong password, or `connection.ssl` with `mode: verify_ca` and a CA that did not sign the server's certificate.
2. Run `binlog_server fetch`: it exits with 1 (correct), and the log holds neither "Access denied" nor the TLS verification error.

### Impact

The most common setup mistakes (credentials, TLS certificates, host and port, a user lacking REPLICATION SLAVE or a client certificate) all look the same; the user has to reproduce the connection with the `mysql` client to find out what is wrong.

### Expected behaviour

The log names the client library's error, e.g. `unable to establish connection to mysql server: Access denied for user 'ssl_user'@'127.0.0.1' (using password: YES)` (log `e.what()` of the caught `core_error`).

**Update (2026-11-23):** the same gap is in a second place. When switching to replication fails, `collector_context::connect()` (`src/operations/collector_context.cpp`, the catch after `switch_to_gtid_replication` / `switch_to_position_replication`) logs only "unable to switch to replication" and drops the `easymysql::core_error` message. A proxy that answers the queries `fetch` sends before the binlog dump showed it: an ERR packet to `SET @source_binlog_checksum` or to `SELECT @@GLOBAL.gtid_purged` (here "Access denied ..."), a result with no rows, two rows, two columns or a NULL value ("query did not return exactly one row" and the like), and a connection reset before the binlog dump command (logged only as "fetching binlog events loop did not reach EOF"). In every case `fetch` exits 1 and stores nothing, so only the reason is missing; an unparsable GTID set is the one case logged with its reason ("cannot parse GTID set"), as it is not a `core_error`. The fix is the same as for the connect: log the exception's message.

### Tests

MTR `fetch_connection_error_reason` (a wrong password, a wrong CA) checks that the log names the reason; it fails today and is a known failure of this ticket. MTR `fetch_ssl_errors` checks that the TLS failures (a wrong CA, a missing CA file, an invalid TLS version, a REQUIRE X509 user without a client certificate) are refused with exit 1; it passes on 8.0.45, 8.4.8 and 9.7.2. Since `89cee1e`: `extra/qa/source_reply_test.py` (Tuesdays position, Fridays gtid), every case but `control` and `gtid_purged_garbage` a known failure of this ticket.

@verified Verified on Linux (Ubuntu 24.04, GCC 14, debug build) against MySQL 8.0.45, 8.4.8 and 9.7.2, on `pbt-init` @ `b337ea1` (upstream main @ `d50b523`).
