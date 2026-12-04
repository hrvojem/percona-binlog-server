---
number: 92
anchor: clientlogging
title: A logged-in client controls the `pull` log: its statements, binlog file names and GTID sets are logged raw and whole at info level, and the GTID set is decoded for the log before any check
type: Bug
component_line: security · regression of PBS-118 · minimysql (network_service)
jira: PBS-166
jira_overview: PBS-166
status: open
status_text: Open
priority: High
component: minimysql (network_service)
related: PBS-118, PBS-152, PBS-156, PBS-71, PBS-70
reached: Any client that has logged in to the replication source (the replication user's password, PBS-139's shipped one, or a compromised replica)
---
### Summary

Since upstream `dd6b598` (PBS-118) `print_client_command()` (`src/minimysql/network_service.cpp:228-262`) writes every client command on one `info` line with the statement, the dump's binlog file name and `gtid_set.str()` as they came: no escaping, no length limit. `command_details` is built before the severity check, so the GTID set of a COM_BINLOG_DUMP_GTID is decoded and printed even when nothing is logged, before the checksum check and on a position-mode storage.

### Reproduction

1. Log in to `pull`'s listener as the replication user and send `COM_QUERY` `SELECT 1\n[2026-01-01T00:00:00.000000] [  error] forged by a replication client`. The log then holds a line that looks like PBS's own error: `[2026-01-01T00:00:00.000000] [  error] forged by a replication client`. CR LF works the same; a lone CR, ANSI escape sequences and NUL bytes reach the log as they are.
2. A binlog file name with a line feed in COM_BINLOG_DUMP or COM_BINLOG_DUMP_GTID forges a line too, before the dump is refused.
3. A 1 MB statement is one 1,001,894-byte log line (4 MB: 4,001,894 bytes; the reply took 6 s on the debug build, 26-29 s on ASan, PBS-156 adds the regex time).
4. COM_BINLOG_DUMP_GTID with a GTID set of 900,000 intervals (a 14.4 MB packet): one 6.6 MB info line, written after 11.4 s on the debug build and after more than 60 s on the ASan build, during which the listener's single thread serves nobody. 50,000 UUIDs: a 2 MB line. Malformed sets (a reversed interval, counts that lie, an unknown format byte, a 40-byte tag) make `print_client_command` throw: the session is closed without an ERR packet; the 40-byte tag is PBS-71's `bad_alloc`.

### Impact

- Log forging: a client writes lines that look like PBS's own, at any severity and with any time stamp, and terminal escape sequences that act on whoever views the log. Before PBS-118 these were `debug` lines, off by default; now they are on at the default level. PBS-152 is the same problem for the user name of a client that has not logged in.
- One command can add 16 MB (a whole frame) to the log, and one large GTID set stalls the listener for every client for 11 s or more.
- The GTID decoder (PBS-70 and PBS-71) is now reached by any logged-in client, in position mode too.

### Expected behaviour

Client-supplied text is escaped (or replaced by its length and a hash) and truncated to a small limit before it is logged; a GTID set is logged as a size or a short prefix and decoded only where the protocol needs it, after the checks.

### Suggested fix

- One helper that escapes control characters (`\n`, `\r`, ESC, NUL, other C0 bytes) and cuts the text at, say, 256 bytes with a "... (N bytes)" marker; use it for every client-supplied field the logger writes (PBS-152's user name too).
- Build `command_details` only when the logger's level lets the line through, and print the GTID set as its interval count unless the level is `trace`.

### Tests

Since `dedc322`: `extra/qa/log_hygiene_test.py` (Wednesdays position, Saturdays gtid), case `log_injection`, a known failure of this ticket.

@verified Verified on Linux (Ubuntu 24.04, GCC 14) with MySQL 8.4.8 on the merge of upstream `dd6b598` into `pbt-init` (the QA host, 2026-11-18), harnesses of `pbt-init` @ `dedc322`. Debug build in both modes and the ASan build in position mode (no sanitizer report). MySQL 8.0 / 9.7, TLS clients and the debug and trace levels were not tested.
