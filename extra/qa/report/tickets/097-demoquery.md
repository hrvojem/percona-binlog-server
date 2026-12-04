---
number: 97
anchor: demoquery
title: The replication listener answers `select * from tbl` with two made-up rows ("Alice Cooper", "Bob")
type: Bug
component_line: minimysql (network_service)
status: open
status_text: Open
priority: Low
component: minimysql (network_service, connection_context)
related: PBS-103
reached: Any client that has logged in to the replication source
---
### Summary

Among the queries the listener knows (`src/minimysql/network_service.cpp:869`), `select * from tbl` returns a fixed result set of columns `id`, `optional_id`, `name`, `surname` with the rows (1, 100, "Alice", "Cooper") and (2, NULL, "Bob", NULL). No replica sends it; it looks like example code for `connection_context::encode_resultset` left in production. It is the only user of the `std::uint64_t` column encoding, which no test reaches.

### Impact

No data exposure: the rows are constants. A logged-in client gets a result set where it should get an error, which can mislead a client or an operator probing the listener, and dead code in the attack surface.

### Suggested fix

Remove the entry (or move it to a test); answer it like any other unknown statement.

### Tests

Found by the coverage measurement of 2026-11-18 (`extra/qa/COVERAGE_GAPS.md`), by reading the unreached functions; not exercised by a test.

@verified From the code at `dd6b598`; not run against a live `pull`.
