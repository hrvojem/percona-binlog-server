---
number: 102
anchor: pullexitonerror
title: In GTID mode, `pull` exits for good on source errors that a later reconnect would get past
type: Bug
component_line: pull (collector_context), easymysql (connection)
status: open
status_text: Open
priority: Medium
component: operations (collector_context, pull_operation), easymysql (connection)
related: PBS-176
reached: `pull` in GTID mode while the source's `gtid_mode` is changed (migration to or from ON), or a purge races its first start
---
### Summary

The README says that in `pull` mode "any network-related error … does not result in immediate termination of the program. Instead, another reconnection attempt is made." `connection::fetch_binlog_event()` treats only `CR_SERVER_LOST` as a lost connection (`src/easymysql/connection.cpp:557`). Every other error is raised, including each ER 1236 that the source sends in reply to `COM_BINLOG_DUMP_GTID`. `receive_binlog_events()` does not catch it, so `pull` exits with code 1 and takes its replication listener down with it.

Some of these errors are permanent, for example when the source has purged GTIDs that the storage lacks. Others clear on their own, and a reconnect after `idle_time` would succeed:

1. **The source is below `gtid_mode=ON` when `pull` (re)connects**, for example during the documented OFF → OFF_PERMISSIVE → ON_PERMISSIVE → ON migration, or when stepping back down. MySQL refuses an auto-position dump at every mode except ON: `The replication sender thread cannot start in AUTO_POSITION mode: this server has GTID_MODE = ON_PERMISSIVE instead of ON.`
2. **A running dump reaches an anonymous transaction**, committed after the source stepped down to OFF_PERMISSIVE, and no GTID that the storage lacks follows it. After the source's next rotation, a new dump starts in the new binlog and gets past it.
3. **On a first start with an empty storage, the source purges a binlog between `SELECT @@GLOBAL.gtid_purged` and `COM_BINLOG_DUMP_GTID`.** The source then answers that it purged required binary logs. A reconnect reads `gtid_purged` again and works.

### Steps to reproduce

Run `extra/qa/source_change_test.py --mode gtid --scenarios gtid_mode,gtid_mode_mixed` against MySQL 8.4.8. It runs `pull` in GTID mode under a write load while it walks the source's `gtid_mode` from ON down to OFF and back up, and it starts `pull` again whenever it exits.

`pull` exited 30 times in the `gtid_mode` scenario and 18 times in `gtid_mode_mixed`. Each time it (re)connected while the source was at OFF, OFF_PERMISSIVE or ON_PERMISSIVE, and each exit has the same form:

```
std::system_error caught: cannot fetch binlog event: The replication sender thread cannot start in AUTO_POSITION mode: this server has GTID_MODE = ON_PERMISSIVE instead of ON.: CR_1236
```

Without the harness's restarts, `pull` would have stayed down after the source returned to ON. The data `pull` stored has no duplicates or holes.

### Analysis

A TLA+ model of `pull` in GTID mode (`extra/qa/tla/PbsPullGtid.tla`) explores every interleaving of the following, within small bounds:

- on the source: commits, rotations, purges, restarts and `gtid_mode` steps, with the source following MySQL's auto-position rules;
- on PBS: kills and dropped connections.

Its results:

- The current code never stores a transaction twice, never skips one and never stores a foreign one (592,727 states).
- Its exits are of exactly two kinds. Either no auto-position client could ever continue, or the exit is one of the three cases above. Case 3 comes from the model only, and so does case 2: in the harness, every exit was case 1.
- With reconnect-on-error instead of exit, the same safety properties hold. `pull` also eventually holds every GTID transaction the source has, unless the source stays below ON or a permanent condition applies (844,164 states).

### Impact

A `gtid_mode` migration or rollback on the source stops binlog collection, and the replicas of `pull` lose their source until someone restarts the service. If the source purges binlogs in the meantime, the gap is permanent. A MySQL replica's I/O thread also stops on ER 1236, but `pull` is meant to run unattended, and the README promises reconnection.

### Expected behaviour

Treat ER 1236 replies that can clear like a lost connection: log the source's message, wait `idle_time` and reconnect. These are the "GTID_MODE = … instead of ON" refusal, "Cannot replicate anonymous transaction when AUTO_POSITION = 1", and a purged-GTIDs reply while the storage is empty. Exit, or keep retrying with an error-level log line, only when the source has purged GTIDs that a non-empty storage lacks. Alternatively, document that `pull` must run under a supervisor that restarts it, as for PBS-176.

### Tests

`extra/qa/source_change_test.py`, scenarios `gtid_mode` and `gtid_mode_mixed` (not in the nightly yet). The model is `extra/qa/tla/PbsPullGtid.tla`: `MC_pull_exitknown` confirms that only the three cases remain, `MC_pull_exitother` shows that case 2 is reachable, and `MC_pull_retry` checks the reconnecting variant. It runs on the QA host in about a minute.

@verified Reproduced on 2026-12-04 with a debug build of `pbt-init` at `7532ed4` (upstream main with PBS-153) against MySQL 8.4.8; model checked with TLC 2026.12.03.
