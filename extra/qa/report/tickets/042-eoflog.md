---
number: 42
anchor: eoflog
title: Every client disconnect from the replication source is logged as an error
type: Bug
component_line: minimysql (replication source)
jira: PBS-115
jira_overview: PBS-115
status: open
status_text: Open
priority: Low
component: minimysql (network_service::handle_exception)
reached: Any client of `pull` that closes its connection (`mysqlbinlog` finishing, a replica reconnecting)
field_order: Status|Priority|Component|Jira|Related
related: PBS-179 (the same log line, reported as not decipherable)
field.Jira: PBS-115
---
### Summary

`network_service::handle_exception()` logs a session's `boost::system::system_error` at info level for timeouts, aborted operations and a peer closing the connection, and at error level otherwise. It only looks at these codes when the error's category is `boost::asio::error::get_system_category()`. But `boost::asio::error::eof` is in the `asio.misc` category, so the `case boost::asio::error::eof` branch can never match (its value, 2, means `ENOENT` in the system category). A client that closes its connection is logged as:

```
[  error] net    : system error caught in session 127.0.0.1:NNNNN: asio.misc:2
  frame header read error: End of file [asio.misc:2 ...]
```

### Impact

- Every normal disconnect, such as `mysqlbinlog` finishing a dump or a replica reconnecting, shows up as an error in the `pull` log. Monitoring that alerts on error lines raises false alarms, and real session errors are harder to spot. 11 such lines in one run of `pull_heartbeat_test.py`.

### Suggested fix

Check the code against the error enums instead of the category: `if (code == boost::asio::error::eof || code == boost::asio::error::connection_reset)` (comparison with an enum value uses its own category), and likewise for `timed_out` and `operation_aborted`.

### Tests

- Found by the coverage measurement of 2026-10-28 (`extra/qa/COVERAGE_GAPS.md`, row 8): the listener fuzzer enters `handle_exception` 3,738 times and never reaches the specific branches. A unit test calling it with each error code would cover it.

### Update (2026-10-29): also when a client dies during a dump

The first run of `pull_soak_test.py` (15 minutes, clients killed with SIGKILL during their dumps) logged 19 lines `[error] net : system error caught in session 127.0.0.1:<port>: system:32`. That is EPIPE: the listener writes the next event or heartbeat to a client that is gone. `handle_exception` treats only `timed_out`, `operation_aborted`, `eof` and `connection_reset` as routine, so a broken pipe is logged at error level too. The fix should treat `broken_pipe` (and, for completeness, `connection_aborted`) like `connection_reset`.

@verified Verified on Linux (Ubuntu 24.04, GCC 14, debug build) by reading the code and in the `pull` logs of `pull_heartbeat_test.py` runs, on upstream main @ `e73a817`.
