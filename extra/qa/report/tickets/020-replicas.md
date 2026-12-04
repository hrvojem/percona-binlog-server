---
number: 20
anchor: replicas
title: MySQL replicas cannot replicate from the replication source of `pull` mode
type: Bug
component_line: minimysql (replication source)
jira: PBS-120
jira_overview: PBS-120
status: fixed
status_text: Fixed upstream
article_status: Fixed upstream: position mode in `f7b6fef` (PBS-90), GTID auto-position in `7cd6e24` (PBS-29 part 2), its start for uneven replica sets in `2d7dc80` (PBS-29 part 3), TLS replicas in `6b0960f` (PBS-31), refusing replicas that miss purged GTIDs in `1659166` (PBS-120); the replica-ahead check declined by design
priority: High
component: minimysql (network_service, connection_context)
reached: MySQL replicas of `pull`; a GTID auto-position replica that lacks GTIDs `pull` no longer has is refused with ER 1236 since `1659166`; position mode works since `f7b6fef`, GTID auto-position since `7cd6e24`, with uneven replica sets since `2d7dc80`
---
### Summary

The README describes the `replication_source` listener of `pull` mode as one "so that downstream replicas can dump binary log events from it". A MySQL replica cannot. Its I/O thread runs a fixed set of queries before it asks for binlog events, and the listener answers only a few exact query strings (those `mysqlbinlog` sends) with a result; everything else gets a syntax error (`network_service.cpp`, `known_queries`). The replica stops at the second query.

With a MySQL 8.0.45, 8.4.8 or 9.7.2 replica (`CHANGE REPLICATION SOURCE TO SOURCE_HOST=..., SOURCE_PORT=<replication_source.port>, SOURCE_USER='rpl', ...; START REPLICA`), in position mode and in GTID auto-position mode, the I/O thread stops with:

```
1064: The replica I/O thread stops because a fatal error is encountered when
it try to get the value of SERVER_ID variable from source. Error: Syntax error
```

A MySQL 9.7.2 replica does not get that far by default: it requires SSL unless `SOURCE_SSL=0` is given, and the listener does not support TLS, so the I/O thread stops with `2026: SSL connection error: SSL is required but the server doesn't support it`. With `SOURCE_SSL=0` it stops at `SELECT @@GLOBAL.SERVER_ID` as above.

### Update (2026-10-14): position mode works since PBS-90

Upstream `f7b6fef` (PBS-90) answers the handshake above. It adds `replication_source.server_id` and `replication_source.server_uuid` to the configuration, accepts `COM_REGISTER_SLAVE`, and refuses a dump from a client that did not set `@source_binlog_checksum`. Re-checked with `extra/qa/pull_replica_test.py` (a real replica of `pull`, data compared with the source) on MySQL 8.0.45, 8.4.8 and 9.7.2:

- Position mode (`SOURCE_AUTO_POSITION=0`): the replica's data matches the source's on all three versions.
- GTID auto-position: still fails; `COM_BINLOG_DUMP_GTID` is answered with "unknown command" (the README now says so).
- Heartbeats: the `SET @source_heartbeat_period` statement is accepted and ignored; none are sent.
- TLS: still none; a MySQL 9.7 replica needs `SOURCE_SSL=0`.

The suggestion below to report `GTID_MODE` from the storage's replication mode, which PBS-90 implemented, turns out to be wrong when the source uses GTIDs and PBS stores in position mode: see PBS-102.

### Update (2026-10-27): GTID auto-position still fails after PBS-29 part 1

PBS-29 part 1 (`c31c880`) adds COM_BINLOG_DUMP_GTID packet handling, but a GTID auto-position replica still cannot replicate. In the nightly of `pbt-init` @ `66b3d30` (upstream main @ `c31c880`), `pull_replica_test.py` on MySQL 8.4.8 still fails in GTID mode: `pull` answers the dump with `unknown command`, the replica's I/O thread is `OFF`, and nothing is replicated. Position mode passes. Only MySQL 8.4.8 was re-checked.

### Update (2026-10-29): GTID auto-position works since PBS-29 part 2

PBS-29 part 2 (`7cd6e24`) implements `COM_BINLOG_DUMP_GTID`: `pull` decodes the replica's GTID set and streams the stored transactions the replica does not have. On `pbt-init` @ `eea35f7`, `pull_replica_test.py` on MySQL 8.4.8 passes in both modes: a GTID auto-position replica of `pull` ends with the source's data. `ReplicationSourceDumpGtidSendsTheMissingTransactions` confirms that the stream holds exactly the missing transactions, in stored order, whatever else the replica's set holds.

What remains:

- A replica that lacks a GTID the storage no longer holds (purged, or never fetched) gets the stored transactions and EOF, and so silently misses transactions. MySQL refuses it with ER 1236 ("Cannot replicate because the source purged required binary logs"). The commit message lists GTID history validation as follow-up work. Shrunk example: the storage starts at GNO 2, the replica has an empty set. End to end (`pull_gtid_test.py` case `purged`, `pbt-init` @ `48c74a4`, MySQL 8.4.8): after `purge_binlogs` removes the older half of the binlogs, a replica with an empty set is streamed transactions 80-104 of 1-104 and stays connected with no error; its SQL thread then fails on a table created by a missing transaction.
- A replica whose set has GTIDs of the source's UUID beyond anything the storage holds is accepted and waits. MySQL refuses it with ER 1236 ("the replica has more GTIDs than the source has"). `pull_gtid_test.py` case `ahead`: a replica with `uuid:1-104:1000000` against a storage holding `uuid:1-104`; `pull` logs the set and streams nothing.
- A MySQL 9.x replica still needs `SOURCE_SSL=0`, as the listener has no TLS (see above).

### Update (2026-11-04): PBS-29 part 3 positions the dump; the GTID history checks are still missing

PBS-29 part 3 (`2d7dc80`) changes where an auto-positioned dump starts: `pull` starts at the first stored binlog that holds a GTID the replica lacks, and the replica skips the transactions it already has. Checked on `pbt-init` @ `b24e653` and later:

- `extra/qa/pull_gtid_set_test.py` (new, every night) gives a replica uneven GTID sets against six stored binlogs: a gap across a binlog boundary, everything from the middle of a binlog, two separate gaps, only the first or only the last transaction, none of a second UUID, only the tagged GTIDs (8.3+), and nothing missing (later transactions must still arrive). All 10 cases pass on MySQL 8.0.45, 8.4.8 and 9.7.2: the replica ends with exactly the missing rows and the source's GTID_EXECUTED.
- `extra/qa/pull_variety_test.py` (new, every night): GTID auto-position replicas of `pull` end with the source's data for a broad workload (every column type, row images, partial JSON, compression, DDL with routines and a trigger, XA, an 8 MB row, tagged GTIDs, empty transactions), both live and replayed from the storage, on 8.0.45, 8.4.8 and 9.7.2.
- `ReplicationSourceDumpGtidSendsTheMissingTransactions` was adapted to the new start: the expected stream now begins at the first binlog with a missing GTID.
- TLS: since PBS-31 parts 2–3 (`6b0960f`) the listener performs the TLS handshake, and a replica with `SOURCE_SSL=1` replicates in `pull_tls_test.py` (MySQL 8.4.8). A MySQL 9.x replica therefore no longer needs `SOURCE_SSL=0` once `pull` has an `ssl` section; this was not yet run with a 9.7 replica.

Part 3 does not change the two gaps above: `pull` still does not compare a replica's GTID set with the GTIDs it holds. In the nightly of 2026-11-04 (`pbt-init` @ `b24e653`, upstream main @ `2d7dc80`, MySQL 8.4.8):

- `pull_gtid_test.py` case `purged` still fails: after `purge_binlogs`, a replica with an empty GTID set is streamed only what is left, with no error; MySQL would refuse it with ER 1236.
- `pull_gtid_test.py` case `ahead` still fails: a replica with a GTID of the source's UUID beyond anything stored is accepted and waits; MySQL would refuse it with ER 1236.
- `ReplicationSourceDumpGtidSendsTheMissingTransactions` still fails in the debug, ASan and release builds for a replica that lacks a GTID the storage no longer holds.

So what is left of this ticket is GTID history validation: refuse a replica whose set lacks GTIDs older than the first stored binlog's `previous_gtids` (purged), or holds GTIDs of the storage's own source beyond what is stored (ahead), with the ER 1236 messages MySQL uses.

### Update (2026-11-12): GTID history validation in PBS-120

Upstream `1659166` ("PBS-120 feature: Refuse GTID-based replicas missing GTIDs purged from the storage", #234) adds `sender_context::check_for_non_empty_and_validate()`, which `handle_binlog_dump_command()` calls before it streams anything:

- **Purged:** in GTID mode, when the storage's purged GTIDs are not all in the replica's set, the dump is refused with ER 1236 and MySQL's ER_SOURCE_HAS_PURGED_REQUIRED_GTIDS text, naming the replica's set and the missing transactions. This is the `purged` case above.
- **Ahead:** declined by design. The code comment explains that PBS never originates transactions and its `replication_source.server_uuid` never appears in a GTID, so a replica that is ahead with GTIDs of other UUIDs (for example because PBS lags behind its source) is accepted and waits, as with a MySQL intermediate replica. The `ahead` case of `pull_gtid_test.py` expects ER 1236 and should be changed to expect that the replica waits.
- **Also new:** a dump that names a binlog the storage does not hold is refused with ER 1236 "Could not find first log file name in binary log index file", in both modes. On an empty storage this still refuses a named binlog (PBS-111).

Upstream added the MTR test `binlog_streaming.rs_gtid_purged`. Not yet re-verified on `pbt-init`: the merge (`281304f`) changes how `sender_context` is driven (`get_event()` now throws until the check has passed), so the property tests and the stored-binlog fuzzer that read through it need adapting first. After that, `pull_gtid_test gtid/purged` and `ReplicationSourceDumpGtidSendsTheMissingTransactions` are expected to pass and leave the nightly's known failures.

### What a replica sends

Recorded from a MySQL 8.4 source's general log while an 8.4 replica connected (the same in both modes):

1. `SELECT UNIX_TIMESTAMP()`
2. `SELECT @@GLOBAL.SERVER_ID` (an error here is fatal)
3. `SET @master_heartbeat_period = <ns>, @source_heartbeat_period = <ns>`
4. `SET @master_binlog_checksum = @@global.binlog_checksum, @source_binlog_checksum = @@global.binlog_checksum` (the listener knows only the `'NONE'` form `mysqlbinlog` sends)
5. `SELECT @source_binlog_checksum`
6. `SELECT @@GLOBAL.GTID_MODE`
7. `SELECT @@GLOBAL.SERVER_UUID`
8. `SET @slave_uuid = '<uuid>', @replica_uuid = '<uuid>'`
9. `COM_BINLOG_DUMP` (position mode) or `COM_BINLOG_DUMP_GTID` with the replica's GTID set (auto-position).

Beyond the queries: `COM_BINLOG_DUMP_GTID` is parsed (`connection_context.cpp:440`) but answered with "unknown command", the listener reports its version as `9.7.0`, and it sends no heartbeats, which a replica also relies on. (Honouring the requested start position and sending artificial ROTATE events, [[21]] and PBS-86, were fixed upstream in `a338dde`.)

### Impact

- The Binlog Server cannot be used as a replication source for MySQL replicas, which the README presents as the purpose of `pull` mode's listener. Only `mysqlbinlog` in text mode works against it today.
- Without TLS on the listener, MySQL 9.x replicas need an explicit `SOURCE_SSL=0`, and the binlog stream travels unencrypted.

### Expected behaviour

A MySQL 8.0 / 8.4 replica pointed at the listener replicates the stored binlogs (position-based and GTID auto-position), or the README states that only `mysqlbinlog` is supported.

### Suggested fix

- Answer the queries above: `SERVER_ID` and `SERVER_UUID` of the Binlog Server (configurable), the checksum algorithm of the stored binlogs, `GTID_MODE` from the storage's replication mode, the current time; accept the `SET` statements (and use the heartbeat period).
- Implement `COM_BINLOG_DUMP_GTID` by finding the first binlog that holds a GTID missing from the replica's set (the storage already keeps per-binlog GTID sets). The start position of `COM_BINLOG_DUMP` is already honoured since [[21]] was fixed.
- Send heartbeat events while idle (artificial ROTATE events are sent since PBS-86 was fixed).
- Support TLS on the listener (configurable certificate and key), so that replicas with the default `SOURCE_SSL=1` of MySQL 9.x can connect.

### Tests

- `extra/qa/pull_replica_test.py` starts a source MySQL server, `binlog_server pull` and a replica MySQL server, points the replica at `pull` in position and GTID auto-position mode, and requires the replica's data to match the source's; on failure it reports the replica's I/O error and the statements `pull` rejected. It sets `SOURCE_SSL=0` so that 9.x replicas reach the query stage. It failed in both modes when this ticket was written; it has passed in position mode since PBS-90 and in GTID mode since PBS-29 part 2.
- `extra/qa/pull_gtid_test.py`: cases `purged` and `ahead` fail until GTID history validation exists (known failures of this ticket in the nightly).
- `extra/qa/pull_gtid_set_test.py` and `extra/qa/pull_variety_test.py`: auto-positioning for uneven replica sets and the replica's data for a broad workload; both pass.
- `tests/replication_source_property_test.cpp`: `ReplicationSourceDumpGtidSendsTheMissingTransactions` (known failure of this ticket).

@verified Verified on Linux (Ubuntu 24.04, GCC 14, debug build) with MySQL 8.0.45, 8.4.8 and 9.7.2 replicas, and the query list recorded from a MySQL 8.4.8 source. Re-checked 2026-11-04 on `pbt-init` @ `b24e653` (upstream main @ `2d7dc80`, PBS-29 part 3): the GTID history part is still open. Closed by PBS-120 (`1659166`, 2026-11-11) as described in the 2026-11-12 update. Re-verified 2026-11-12 on `pbt-init` @ `281304f` (the merge of upstream main @ `2b18690`) with MySQL 8.4.8 replicas: `pull_gtid_test` `purged` now gets ER 1236 (the replica reports 13114, 'the source purged required binary logs', missing transactions named) and nothing is streamed; `ahead` stays connected with no error and receives the next transaction, as designed; `catch_up` and `restart` still pass. The property `ReplicationSourceDumpGtidSendsTheMissingTransactions` passes once its test storage records the purged GTIDs in its metadata (`03c01a9`).
