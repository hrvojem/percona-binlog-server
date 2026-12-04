---
number: 44
anchor: rsheartbeatssl
title: MTR `binlog_streaming.rs_heartbeat` hangs on MySQL 9.7: the replica requires SSL
short_title: MTR `rs_heartbeat` hangs on MySQL 9.7: the replica requires SSL
type: Bug
component_line: MTR (binlog_streaming)
jira: PBS-117
jira_overview: PBS-117
status: closed
status_text: Closed: cannot reproduce
priority: Low
component: MTR (binlog_streaming)
reached: Running the MTR suite against MySQL 9.7 (the test, not the server)
field_order: Status|Priority|Component|Jira
field.Jira: PBS-117
---
### Summary

`rs_heartbeat` (added in PBS-30, `e73a817`) times out on MySQL 9.7.2 after the full 30-minute test case timeout; it passes on 8.0 and 8.4 in about 25 s. The replica never connects to the `pull` listener:

```
[ERROR] [MY-010584] [Repl] Replica I/O for channel '': Error connecting to source 'rpl@127.0.0.1:<port>'. This was attempt 1/1, with a delay of 1 seconds between attempts. Message: SSL connection error: SSL is required but the server doesn't support it
```

### Cause

The test's `CHANGE REPLICATION SOURCE TO` does not set `SOURCE_SSL`. A 9.7 replica treats the default as SSL required, and the PBS listener has no TLS (PBS-120). The other replica tests, `rs_position_based_replica` and `rs_position_based_replica_gtid_source`, set `SOURCE_SSL=0`.

Once the I/O thread gives up (`SOURCE_RETRY_COUNT=1`), the first `wait_condition` times out. The following `SOURCE_POS_WAIT(..., 60)` wait then keeps polling until the test case timeout, so a single failure costs 30 minutes.

### Suggested fix

Add `SOURCE_SSL=0` to the `CHANGE REPLICATION SOURCE TO` in `rs_heartbeat.test`, and the same line to `rs_heartbeat.result`.

### Reproduction

`./mtr binlog_streaming.rs_heartbeat` against a MySQL 9.7.2 distribution: fails on every run.

### Update (2026-11-02)

Since PBS-31 parts 2–3 (`6b0960f`) the listener completes TLS handshakes (PBS-119 fixed). `rs_heartbeat` still fails on 9.7.2 with the same error, because its `pull` has no `ssl` section. Either fix now works: `SOURCE_SSL=0` as above, or an `ssl` section in the test's configuration (the MTR certificate `rs_cert.pem` / `rs_priv.pem`, as `rs_authentication` uses), which also tests heartbeats over TLS.

**Update (2026-12-04, Jira):** PBS-117 was closed as Cannot Reproduce: since the replication source supports TLS, the test no longer hangs on MySQL 9.7.

@verified Verified on Linux (Ubuntu 24.04, GCC 14, debug build) against MySQL 9.7.2, on `pbt-init` @ `4f3a470` (upstream main @ `e73a817`): the nightly of 2026-10-29 and a manual rerun. Listed as a known failure of the nightly (`mtr_known_failures.txt`, `9.7 rs_heartbeat`).
