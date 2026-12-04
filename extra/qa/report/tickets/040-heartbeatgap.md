---
number: 40
anchor: heartbeatgap
title: No heartbeats while a caught-up replica waits in a new binlog that holds only the binlog magic
type: Bug
component_line: operations (replication source) · follow-up to PBS-30
jira: PBS-113
jira_overview: PBS-113
status: open
status_text: Open
priority: Medium
component: operations (sender_context, sender_single_file_context), minimysql (heartbeat_sender)
related: PBS-99, PBS-96
reached: A blocking COM_BINLOG_DUMP client of `pull` that asked for heartbeats, after the source rotates its binlog and then goes quiet (scheduled `FLUSH BINARY LOGS`, a source restart)
field_order: Status|Priority|Component|Jira|Introduced in|Related
field.Jira: PBS-113
field.Introduced in: `8b41900` (PBS-30)
---
### Summary

PBS-30 sends HEARTBEAT_LOG_EVENT_V2 events while a blocking dump is idle. `heartbeat_sender::send_if_due()` asks `sender_context::generate_heartbeat()` for the event, and that delegates to the current `sender_single_file_context`, which reports "not ready" until it has read the binlog's preamble (FORMAT_DESCRIPTION and PREVIOUS_GTIDS_LOG) and entered its main loop. When a reader reaches the end of binlog N and binlog N+1 exists but holds only the 4-byte binlog magic, `sender_context` has already moved to N+1, so no heartbeat is generated until N+1's first events reach storage. Every idle wake-up skips the beat and restarts the countdown.

### How long it lasts

The collector creates N+1 on rotation, but it does not count N+1's FORMAT_DESCRIPTION and PREVIOUS_GTIDS_LOG as a complete transaction: `reader_context::is_at_transaction_boundary()` is false until the first transaction in N+1 has ended. So the storage keeps those two events buffered whatever the checkpoint settings, and N+1 holds only the magic until:

- its first transaction has been written and a checkpoint follows (with `checkpoint_size` 1 that is the first transaction itself); or
- the next rotation, without checkpointing.

So a source that rotates and then stays quiet, for example after a scheduled `FLUSH BINARY LOGS` or a restart, leaves every caught-up client of `pull` without heartbeats for as long as it stays quiet, even with the smallest checkpoint. A quiet source is exactly when heartbeats are needed.

### Reproduction

1. Write `binlog.000001` with its FORMAT_DESCRIPTION and PREVIOUS_GTIDS_LOG events, close it, and open `binlog.000002` without writing to it.
2. Read with a `sender_context` from the beginning until it returns `waiting`: ROTATE, FORMAT_DESCRIPTION, PREVIOUS_GTIDS_LOG.
3. `generate_heartbeat()` returns `false`. With `binlog.000002` filled, or without a second binlog, it returns a heartbeat for the replica's position.

### Impact

- A MySQL replica of `pull` that hears nothing for `replica_net_timeout` (60 s by default; the heartbeat period defaults to half of it) drops the connection and reconnects, repeatedly, for as long as the source stays quiet after a rotation. Reproduced end to end, see below.
- Monitoring that relies on heartbeats (`Count_received_heartbeats`, `LAST_HEARTBEAT_TIMESTAMP`) sees a stalled source.

### Update (2026-11-24): measured with simulated time

Seen under the [Shadow](https://shadow.github.io) network simulator (`extra/qa/shadow_test.py`, MySQL 8.4.8 source and replica on their own simulated hosts, the nightly's debug build of `pull`, 2026-11-24), case `heartbeat`. The replica uses `SOURCE_HEARTBEAT_PERIOD=1` and `replica_net_timeout` 10. It is caught up when the source runs `FLUSH BINARY LOGS` and then writes nothing.

- **Position mode:** the replica waits in `binlog.000006`, which `pull` stores as the magic only. It received 0 heartbeats in 20 quiet seconds. It reconnects every 11 s (the net timeout plus the 1 s connect retry): `pull` logs a new `binlog_dump` for `"binlog.000006":4` every 11.0 s.
- **GTID mode** (rewrite mode, where the source's rotation does not start a new binlog in the storage): 20 heartbeats in the same 20 s, as configured.

### Expected behaviour

While a blocking dump is idle and the replica asked for heartbeats, a heartbeat is sent every period. It reports the replica's current coordinates, as a MySQL source does: the binlog named by the last artificial ROTATE sent and the end of the last event sent in it. While N+1 holds only the magic and its ROTATE has not been sent yet, that is the end of N.

### Suggested fix

- In `sender_context`, keep the coordinates (and the server_id and checksum setting) of the last position actually streamed, and let `generate_heartbeat()` fall back to them while the current single-file context is not in its main loop; or
- do not move to N+1 while it holds only the magic (return `waiting` from N, as the alternative fix of PBS-99 suggested).

### Tests

Since the 2026-11-24 Shadow tests: `extra/qa/shadow_test.py`, case `heartbeat` (Wednesdays in the nightly, position mode), a known failure of this ticket.

- `tests/sender_context_property_test.cpp`: `IdleHeartbeatReportsTheReplicaCoordinates` streams a generated storage until it is idle, from the beginning or from a position, with no next binlog, a next binlog holding only the magic, or one filled before or after the reader reaches it, and requires a heartbeat reporting the replica's coordinates with a zero timestamp, the binlog's server_id, the position in the header and a valid CRC32. It fails in every run in the debug, release and ASan builds, shrinking to a first binlog holding only its preamble and an empty next binlog: `no heartbeat while idle at binlog.000001:158`. Without the magic-only states it passes 3 of 3 runs, so the heartbeat content is right whenever one is generated.
- `tests/storage_property_test.cpp`: `StorageConcurrentReadBackMatchesDisk` now also checks every heartbeat its two concurrent readers generate at idle points (134 in 100 cases) against the stream they received; it passes in the debug, release, ASan and TSan builds.
- `extra/qa/pull_heartbeat_test.py` runs a real MySQL replica of `pull` (checkpoint after every transaction) with `SOURCE_HEARTBEAT_PERIOD=1` and `replica_net_timeout=4`, lets it catch up, and keeps the source quiet for 20 s. The nightly runs it every night against MySQL 8.4.

### End-to-end result (2026-10-28)

Same result on MySQL 8.0.45, 8.4.8 and 9.7.2:

- source quiet without a rotation: 20 heartbeats in 20 s, no reconnects, I/O thread `ON`;
- source quiet after `FLUSH BINARY LOGS`: no heartbeats, 3 reconnects in 20 s (each "Starting replication from file 'binlog.000002', position '4'"), I/O thread `CONNECTING`. The stored `binlog.000002` stays 4 bytes, and `pull` logs "heartbeat due but stream not yet positioned in a binlog file, skipping" on every connection.

@verified Verified on Linux (Ubuntu 24.04, GCC 14, debug, release and ASan builds) with the property test on `pbt-init` @ `68ff18c` (upstream main @ `e73a817`). Reproduced end to end with MySQL 8.0.45, 8.4.8 and 9.7.2 replicas of a debug build of `pull` on `pbt-init` @ `3e18239`.
