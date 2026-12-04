---
number: 31
anchor: prefixmatch
title: The replication source accepts any statement that starts with a known variable name
type: Bug
component_line: minimysql (replication source) · follow-up to PBS-90
jira: PBS-103
jira_overview: PBS-103
status: partly
status_text: Partly fixed (PBS-30)
article_status: Open; partly fixed upstream in `fcf3081` (PBS-30)
priority: Low
component: minimysql (network_service, handshake_query_patterns)
related: PBS-90 (`f7b6fef`)
reached: Any client of `pull` sending a `SET @source_heartbeat_period…`, `SET @master_heartbeat_period…`, `SET @slave_uuid…` or `SET @replica_uuid…` statement
---
### Summary

PBS-90 answers the parameterised `SET` statements a MySQL replica sends by prefix: `known_prefix_queries` in `network_service.cpp` (around line 682) holds `"SET @source_heartbeat_period"`, `"SET @master_heartbeat_period"`, `"SET NAMES "`, `"SET @slave_uuid"` and `"SET @replica_uuid"`, and a statement matches when it `starts_with` one of them. Only `"SET NAMES "` ends with a delimiter. The variable names do not, so the prefix also matches a longer variable name or a statement with nothing after the name: `SET @source_heartbeat_period`, `SET @slave_uuidx = 1` or `SET @replica_uuid_whatever` are all answered OK and ignored, while MySQL would set a different user variable or report a syntax error.

### Impact

- Low: no replica sends such statements. A client that misspells a variable gets OK instead of an error, which hides its mistake.
- Once the heartbeat period or the replica UUID is acted upon (the TODOs in the code), a longer variable name would be parsed as one of them.

### Expected behaviour

A prefix matches only when the variable name is followed by a space or `=` (or, for `SET NAMES`, a space), so `SET @slave_uuid = '…'` and `SET @slave_uuid='…'` match and `SET @slave_uuidx = 1` does not.

### Suggested fix

Store the delimiter as part of the match rule (check that the character after the prefix is a space or `=`), or match the statement with a small pattern per entry.

### Update (2026-10-28): partly fixed by PBS-30

Upstream `fcf3081` (PBS-30) replaced the prefix match with case-insensitive regular expressions (`src/minimysql/handshake_query_patterns.hpp`). A longer variable name (`SET @slave_uuidx = 1`, `SET @replica_uuid_whatever`) and a heartbeat statement without a value (`SET @source_heartbeat_period`) are now refused. Still accepted, because `\b` also matches at the end of the statement and before any non-word character:

- `SET @slave_uuid`, `SET @replica_uuid` and `SET NAMES` with nothing after them;
- anything after them that starts with a non-word character, e.g. `SET @slave_uuid garbage` or `SET @replica_uuid.x = 1`;
- a heartbeat period followed by other text: `SET @source_heartbeat_period = 5abc` sets a period of 5 ns (the pattern is not anchored at the end).

Suggested fix: require the assignment in the uuid patterns (`\s*=\s*\S`) and a charset name after `SET NAMES`, and anchor the heartbeat pattern at the end of the value (`[0-9]+\s*(?:,|$)`). The property now shrinks to `SET @slave_uuid` answered OK.

### Tests

- `tests/replication_source_property_test.cpp` runs the real `network_service` in-process with a test client. `ReplicationSourceMatchesStatementsExactlyOrByPrefix` sends every known statement and generated near-misses (an extra suffix, a prefix without its delimiter, a different letter case). It fails on its first runs, shrinking to `SET @source_heartbeat_period` answered OK. With the delimiter rule relaxed in the test's model it passes 100 cases, so this is the only mismatch found.
- The other three properties of the test pass: the checksum variable echoes the last `SET`, a dump is refused with ER 1236 until a checksum is declared, and `SERVER_ID` / `SERVER_UUID` / `GTID_MODE` match the configuration and storage.

@verified Verified on Linux (Ubuntu 24.04, GCC 14, debug build) with the property test, on `pbt-init` @ `e4761af` (upstream main @ `f7b6fef`).
