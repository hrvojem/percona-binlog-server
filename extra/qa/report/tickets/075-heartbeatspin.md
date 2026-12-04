---
number: 75
anchor: heartbeatspin
title: A heartbeat period of 1 ns makes an idle dump send and log thousands of heartbeats a second
type: Bug
component_line: security · minimysql (network_service, heartbeat_sender)
jira: PBS-155
jira_overview: PBS-155
status: fixed
status_text: Fixed upstream
article_status: Fixed upstream in `6ce888c` (PBS-155)
priority: Medium
component: minimysql (network_service, heartbeat_sender)
related: PBS-118, PBS-103
reached: Any client of `pull` with the replica credentials: one `SET` statement and a blocking dump
---
**Update (2026-11-30): fixed upstream.** Upstream `6ce888c` (PBS-155) mirrors MySQL: a requested period below 1 ms is normalised to zero, which disables heartbeats for that session, so the idle dump waits the normal poll interval again; periods of 1 ms and more are unchanged (`network_service.cpp`, with an extended `heartbeat_query_pattern_test`). Re-checked on `pbt-init` @ `075039d` (debug build, MySQL 8.4.8, position mode): the `heartbeat_1ns_blocking_dump` and `heartbeat_1000ns_blocking_dump` cases of `listener_command_fuzz_test` pass, and their known-failure entries are removed (`f9dfeb6`). The TLS variants run in the nightly.

### Summary

`SET @master_heartbeat_period = N` is accepted for any `N` (`network_service.cpp:848-869`); MySQL refuses a period below 1 ms. With a period of 1 ns or 1,000 ns, `heartbeat_sender::wait_cap` returns zero (`heartbeat_sender.cpp:53-61`), so the idle loop of a blocking dump (`network_service.cpp:446-447`) never waits: it sends a heartbeat on every pass, and `send_if_due` logs each one at info level (`heartbeat_sender.cpp:96`).

### Reproduction

1. Log in, declare the checksum, send `SET @master_heartbeat_period = 1, @source_heartbeat_period = 1` and a blocking COM_BINLOG_DUMP from position 4.
2. Once the stored events are sent, over 3 idle seconds: the debug build sends about 4,800 heartbeats a second, uses 3.0 s of CPU time and adds 3.8 MB to the log. The release build sends 9,000 to 15,600 a second, uses 2.0 to 3.0 s of CPU time and adds 7 to 12.7 MB to the log.
3. The same with a period of 1,000 ns. Periods of 0 (no heartbeats) and 2<sup>63</sup>-1 behave correctly, with about 0.01 s of CPU time.

Other clients still log in within 0.04 s: this costs a core and disk space, not availability at once.

### Impact

- One logged-in client keeps a core of the Binlog Server busy and grows its log by 2 to 4 MB a second with a release build, a few hundred gigabytes a day, until the disk the log is on is full. Several such dumps add up.
- A replica misconfigured with a tiny `SOURCE_HEARTBEAT_PERIOD` cannot do this by accident, as MySQL refuses such a value on the replica; a hand-written client can.

### Expected behaviour

A heartbeat period below MySQL's minimum of 1 ms is refused or raised to it, and heartbeats are not logged one by one at info level.

### Suggested fix

- Refuse (or clamp) periods between 1 ns and 1 ms when the statement is handled.
- Log heartbeats at debug level (see PBS-118).

### Tests

`extra/qa/listener_command_fuzz_test.py`, cases `heartbeat_1ns_blocking_dump` and `heartbeat_1000ns_blocking_dump` (added in `732410b`; Wednesdays in the nightly), listed in `extra/qa/nightly/qa_known_failures.txt`. They fail when an idle dump uses more than half a core. `heartbeat_0ns_blocking_dump` and `heartbeat_9223372036854775807ns_blocking_dump` pass.

@verified Verified on Linux (Ubuntu 24.04, GCC 14, the nightly's debug build of 2026-11-15, `pbt-init` @ `732410b`, upstream main @ `2b18690`) with MySQL 8.4.8, 2026-11-16; also the ASan and release builds of the same night, in position and GTID mode.
