---
number: 38
anchor: namedempty
title: A client that names its binlog is disconnected again when it connects before PBS has pulled anything (PBS-91 regression)
type: Bug
component_line: regression · operations (replication source)
jira: PBS-111
jira_overview: PBS-111
status: closed
status_text: Closed: not a bug
priority: Medium
component: operations (sender_context), binsrv (storage_core::get_next_binlog_name)
related: PBS-91, PBS-96
reached: COM_BINLOG_DUMP to `pull` naming a binlog (e.g. `mysqlbinlog --stop-never binlog.000001`, a replica with `SOURCE_LOG_FILE`) while the storage is still empty
field_order: Status|Priority|Component|Introduced in|Related
field.Introduced in: `c31c880` (PBS-29 part 1)
---
### Summary

PBS-91 fixed a startup race. A client that connects to `pull` right after it starts and sends COM_BINLOG_DUMP for a specific binlog at position 4, before the collector has received the first artificial ROTATE and created that binlog, was disconnected: the storage was still empty, and the sender treated "empty storage plus a named binlog" as an error. PBS-91 made an empty storage mean "nothing yet" (EOF; a blocking client keeps polling) whether or not the binlog was named.

PBS-29 part 1 (`c31c880`) changes this back. Its commit message: "An empty requested binlog name waits for the oldest available file when storage is empty. A specific unknown name remains an error." With an empty storage and a named binlog, `sender_context::get_event()` now throws, and the listener closes the connection. The same commit switches upstream's own MTR tests (`rs_blocking_dump`, `rs_blocking_dump_empty_storage`, `rs_tail_reuse` and others) to dump from an empty binlog name, so they no longer cover the named case.

### Reproduction

1. Create a `sender_context` on an empty storage with binlog name `binlog.000001` and position 4 (what a COM_BINLOG_DUMP for `binlog.000001` sent before the collector opened it produces).
2. `get_event()` throws instead of returning `waiting`.
3. With an empty binlog name, it returns `waiting` and, once `binlog.000001` is written, streams it.

### Impact

- `mysqlbinlog --read-from-remote-server --stop-never binlog.000001` started together with `pull` (a binlog backup set up next to it) is disconnected at once and does not retry.
- A MySQL replica configured with `SOURCE_LOG_FILE` / `SOURCE_LOG_POS` that reconnects while `pull` restarts on a new, empty storage gets an error instead of waiting.
- The window is the time between the start of `pull` and the first binlog it creates; PBS-91 notes that a slow collector (Valgrind, a slow source) widens it enough to fail the `rs_blocking_dump` test reliably.

### Update (2026-11-24): reproduced end to end with a MySQL replica, which gives up for good

Seen under the [Shadow](https://shadow.github.io) network simulator (`extra/qa/shadow_test.py`, MySQL 8.4.8 source and replica on their own simulated hosts, the nightly's debug build of `pull`, 2026-11-24), case `replica_early`. The source starts at 14 s, so `pull` (started at 10 s) has not created any binlog when the replica connects at 12 s with `SOURCE_LOG_FILE='binlog.000001', SOURCE_LOG_POS=4`, `SOURCE_CONNECT_RETRY=1`.

- The replica's receiver thread stops with `Last_IO_Errno` 13114: `Got fatal error 1236 from source when reading data from binary log: 'Could not find first log file name in binary log index file'`.
- ER 1236 is fatal for a MySQL replica: it does not retry, whatever `SOURCE_CONNECT_RETRY` and `SOURCE_RETRY_COUNT` say. At the end of the run, 136 s later, the replica still has no rows of the 90 on the source and `Replica_IO_Running: No`. Someone has to run `START REPLICA` again.
- How the replica knows the name: in this test, because it controls the source (`--log-bin=binlog` on a data directory that never had a binary log). In the field a replica knows it only if its operator knows the source's binlog base name, or if it followed this source by file and position before. While the storage is empty PBS cannot tell a name that has not arrived yet from one that never will (`bnlg.000001` against a source that writes `binlog.*`; `bnlg` is the MTR suite's default `base_file_name`, PBS itself has none). So the fix has to choose: an error for any unknown name (today: a correct name asked a few milliseconds early stops the replica for good), waiting for any name (PBS-91's fix: a misconfigured replica hangs silently), or waiting only while PBS knows no binlog name yet, then ER 1236 once it knows the source's names and the requested one is not among them.
- When the replica connects after `pull` has created `binlog.000001` (at 12 s with the source already up: the binlog then holds only the magic), it waits and catches up. In GTID mode an auto-position replica connecting while the storage is empty waits and catches up as well.

### Expected behaviour

As PBS-91 decided: while the storage is empty, a dump that names a binlog waits (blocking) or ends with EOF (non-blocking), and streams that binlog once it exists. A named binlog that is not in a non-empty storage can still be an error (MySQL answers ER 1236 "Could not find first log file name in binary log index file").

### Suggested fix

In `sender_context::get_event()`, treat a named binlog as "not yet" (return `waiting`) while the storage holds no binlog at all, and only report an unknown name as an error once the storage is not empty.

### Tests

Since the 2026-11-24 Shadow tests: `extra/qa/shadow_test.py`, case `replica_early` (Wednesdays in the nightly, position mode), a known failure of this ticket.

- `tests/sender_context_property_test.cpp`: `EmptyStorageIsPolledUntilTheBinlogArrives` (written for PBS-91) polls an empty storage with and without a binlog name, then writes the binlog and requires it to be streamed. It passed before `c31c880` and fails since, shrinking to `name_specified = true` and one poll: `poll 1 of an empty storage failed instead of reporting EOF`. The variant with an empty name passes.
- The from-position variant (`EmptyStorageIsPolledUntilTheBinlogArrivesFromPosition`) is PBS-96.

**Update (2026-11-12):** PBS-120 (`1659166`) moved this check into `sender_context::check_for_non_empty_and_validate()`. A named binlog that the storage does not hold, an empty storage included, is now refused with ER 1236 "Could not find first log file name in binary log index file" instead of a dropped connection. The client is still not polled, so this ticket stands. Read from the code; not yet run.

**Update (2026-12-04, Jira):** PBS-111 was closed as Not a Bug. By design, the replication source waits on an empty storage only for a client that sends an empty binlog name (`SOURCE_LOG_FILE=''`); a client that names a binlog the storage does not have yet gets ER 1236 at once. A MySQL replica stops for good on that error, so such replicas must be set up with an empty name.

@verified Verified on Linux (Ubuntu 24.04, GCC 14, debug build) with the property test on `pbt-init` after merging upstream main @ `c31c880`.
