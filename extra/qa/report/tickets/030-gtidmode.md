---
number: 30
anchor: gtidmode
title: A position-mode Binlog Server of a GTID source cannot serve any MySQL replica
type: Bug
component_line: minimysql (replication source) · follow-up to PBS-90
jira: PBS-102
jira_overview: PBS-102
status: closed
status_text: Closed: won't do
priority: Medium
component: minimysql (network_service)
related: PBS-90 (`f7b6fef`), PBS-120, PBS-175 (open: the same scenario reported again)
reached: A MySQL replica of `pull` when the source has `gtid_mode=ON` (the default on MySQL 9.7) and the storage is in position mode
field_order: Status|Priority|Component|Jira|Related
field.Jira: PBS-102
---
### Summary

Since PBS-90 the listener answers `SELECT @@GLOBAL.GTID_MODE` from the storage's replication mode: `OFF` for a position-mode storage, `ON` for a GTID-mode one. The storage's mode decides how PBS resumes from its source, not what the stored events are. A position-mode storage of a source with `gtid_mode=ON` holds the source's binlogs unchanged, GTID_LOG events included. A replica of such a Binlog Server is then refused either way:

- a replica with `gtid_mode=ON` refuses to start because the source reports `OFF`: `The replication receiver thread cannot start because the source has GTID_MODE = OFF and this server has GTID_MODE = ON. Error_code: MY-013117`;
- a replica with `gtid_mode=OFF` connects, then stops on the first transaction: `Cannot replicate GTID-transaction when @@GLOBAL.GTID_MODE = OFF, at file master-bin.000001, position 158. Error_code: MY-013150`.

MySQL 9.7 defaults to `gtid_mode=ON`, so with default source and replica settings a position-mode Binlog Server cannot be used as a replication source.

### Reproduction

1. Run the MTR test `binlog_streaming.rs_position_based_replica` (added with PBS-90) on MySQL 9.7.2 with the servers' default `gtid_mode`: the replica's I/O thread stops with MY-013117 and the test times out.
2. With `gtid-mode=OFF` on the replica only: MY-013150 at the first transaction.
3. With `gtid-mode=OFF` on the source and the replica (what the test intends, and how it runs on `pbt-init` now): the test passes.

### Expected behaviour

The reported `GTID_MODE` matches the events the replica will receive. A position-mode storage of a GTID source should report `ON`, so that a GTID replica accepts it and a non-GTID replica gets MySQL's normal refusal up front.

### Suggested fix

Derive the answer from the stored stream rather than from the storage mode: for example, report `ON` when the stored binlogs contain GTID_LOG / GTID_TAGGED_LOG events or a non-empty PREVIOUS_GTIDS set, and `OFF` when they contain only ANONYMOUS_GTID events. A configuration override (`replication_source.gtid_mode`) would also do, at the cost of being easy to get wrong. Note: PBS-120's original suggestion to use the storage mode was the source of this.

### Related observations from the same review

- The README says `replication_source.server_uuid` must be lower-case hex, but the check (`is_canonical_uuid`, `std::isxdigit`) also accepts upper case. Either the README or the check should change.
- A MySQL 9.7 replica requires TLS to its source by default; the listener has none (PBS-120), so `SOURCE_SSL=0` is needed. The MTR test now sets it.

**Update (2026-12-04, Jira):** PBS-102 was closed as Won't Do: there is no plan to support this scenario; the replication source can run in GTID mode only when the storage was collected in GTID mode. The behaviour is unchanged: `group_replication_test.py` in position mode stops here, because the replica's I/O thread refuses a source reporting GTID_MODE = OFF.

@verified Verified on Linux (Ubuntu 24.04, GCC 14, debug build) with MySQL 9.7.2 and the MTR test above, on `pbt-init` @ `1b42af9` (upstream main @ `f7b6fef`).
