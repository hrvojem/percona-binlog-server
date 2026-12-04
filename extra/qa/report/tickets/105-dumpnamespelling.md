---
number: 105
anchor: dumpnamespelling
title: A dump that names a binlog in a spelling MySQL accepts (`./binlog.000001`, a directory path, a trailing NUL) is closed without an error
type: Bug
component_line: minimysql (network_service), operations (sender_context)
jira: PBS-187
jira_overview: PBS-187
status: open
status_text: Open
priority: Low
component: minimysql (network_service), operations (sender_context)
related: PBS-112, [[48]]
reached: COM_BINLOG_DUMP to `pull` with a path-like binlog name (scripts passing a path to `mysqlbinlog`)
---
### Summary

A MySQL source resolves the binlog name in `COM_BINLOG_DUMP` by its base name, up to the first NUL byte. Each of these names streams `binlog.000001` from position 4 and ends with EOF:

- `./binlog.000001`
- `/nonexistent/dir/binlog.000001`
- `binlog.000001\0`
- `binlog.000001\0garbage`

The `pull` listener sends no event and no error packet for any of them: it closes the connection. Since PBS-120, a name that is simply unknown gets ER 1236, so these spellings are handled differently from both MySQL and an unknown name.

### Steps to reproduce

Send `COM_BINLOG_DUMP` with binlog name `./binlog.000001`, position 4, flags 0x1 (non-blocking) to a `pull` listener whose storage holds `binlog.000001`, and to the MySQL source. MySQL streams 33 events and EOF. PBS closes the connection with 0 events.

### Impact

A client that builds the name from a path (some backup scripts pass `$datadir/binlog.000001` or `./binlog.000001` to `mysqlbinlog`) sees "Lost connection to MySQL server during query" without a reason, and the listener logs nothing that names the cause.

### Expected behaviour

Either accept the name as MySQL does (use the part after the last `/`, up to the first NUL), or answer ER 1236 "Could not find first log file name in binary log index file", as for an unknown name.

### Tests

`extra/qa/listener_differential_test.py`, case `binlog_dump_names`, in position mode with a position-mode and a GTID-mode source (not in the nightly yet).

@verified Found on 2026-12-04 with a debug build of `pbt-init` at `7532ed4` against MySQL 8.4.8.
