---
number: 69
anchor: reannouncedbinlog
title: A source that announces the current binlog again gets a second preamble and events appended to it
type: Bug
component_line: security · operations (collector_context), binsrv/events (reader_context)
jira: PBS-144
jira_overview: PBS-144
status: open
status_text: Open
priority: Medium
component: operations (collector_context), binsrv/events (reader_context), binsrv (storage_core)
related: PBS-131, PBS-134
reached: A compromised source, or an attacker on a `fetch` / `pull` connection without TLS verification (PBS-134)
---
### Summary

When an artificial ROTATE names a binlog, `collector_context::process_artificial_rotate_event()` compares its position with the storage only when the binlog is still open, and only in position mode (`collector_context.cpp:505-535`). Two sequences get past it:

- **After a normal ROTATE or STOP** (both modes): the binlog has been closed. An artificial ROTATE that names the same binlog at position 4 is accepted, `storage_core::open_binlog()` reopens the latest binlog for append (`storage_core.cpp:287-307`), and the FORMAT_DESCRIPTION, PREVIOUS_GTIDS_LOG and transactions that follow are appended after the binlog's closing ROTATE. `reader_context` treats the preamble as data to store on every cycle after the first (`reader_context.cpp:579-582`).
- **In GTID mode, in the middle of the stream**: at a transaction boundary, an artificial ROTATE with the current name and position 4 passes because GTID mode has no position check; a new preamble and transactions are appended in the middle of the open binlog.

### Reproduction

1. Position mode, with the renaming proxy of `extra/qa/hostile_source_test.py`: after a first `fetch`, the source runs `FLUSH BINARY LOGS` and a workload, and the proxy renames the next binlog to the current one, `binlog.000001`, in the closing ROTATE and in the artificial ROTATE that follows.
2. `fetch` through the proxy exits 0. The storage still holds only `binlog.000001`, now 2,374 bytes: its events, its ROTATE, then a second FORMAT_DESCRIPTION and PREVIOUS_GTIDS_LOG and the next binlog's transactions. `list` reports it as one normal binlog.
3. In GTID mode the same rename made `fetch` exit 1 with the storage intact (only the artificial ROTATE is renamed there, as a GTID resume does not receive the closing one, PBS-80). The GTID-mode sequence in the middle of a stream, described above, was not run.

### Impact

- The stored binlog becomes `[events … ROTATE][FORMAT_DESCRIPTION][PREVIOUS_GTIDS_LOG][events …]`, with `log_pos` values that no longer match file offsets. `fetch` exits 0 and `pull` serves the file to replicas.
- Bytes stored before are not overwritten; this only appends.

### Update (2026-11-16): a replica of such a binlog

The doubled binlog of the reproduction was served by `pull` to a MySQL 8.4.8 replica (from position 4, the source down). The replica ended with exactly the source's rows (the same count and checksum), and neither of its threads reported an error. So this malformed binlog does not corrupt the data of a replica that starts from the beginning (other consumers: the fourth-pass update below); what remains is a stored binlog that is not a copy of any source binlog, with positions that do not match its offsets.

### Expected behaviour

An artificial ROTATE that names a binlog the storage already holds is accepted only at the stored position; anything else stops the collector with an error.

### Suggested fix

- In `process_artificial_rotate_event()`, when the named binlog exists in the storage, require the ROTATE's position to equal `storage_->get_current_position()` in both replication modes, whether or not the binlog is open.
- Optionally refuse to append to a binlog whose last stored event is a ROTATE or STOP.

**Update (2026-11-16, third pass):** GTID mode does not refuse the variant in the middle of a stream. After a complete transaction the proxy injects an artificial ROTATE naming the open binlog at position 4 and copies of its FORMAT_DESCRIPTION and PREVIOUS_GTIDS_LOG; the position is compared only in position mode (`collector_context.cpp:518-535`), where the same sequence is refused ("unexpected binlog position in artificial rotate event", exit 1). In GTID mode `fetch` exits 0 with no error: the stored binlog is 2,330 bytes for the source's 2,176, with a second FORMAT_DESCRIPTION at offset 1,498 and log_pos values after it that no longer match file offsets. A MySQL replica of `pull` in auto-position mode still ended with the source's data; position-based tools on that file were not tried.

**Update (2026-11-16, fourth pass):** priority raised from low to medium: a replica started from the beginning tolerates such a binlog, other consumers do not (`extra/qa/damaged_binlog_consumers_test.py`). `mysqlbinlog --read-from-remote-server --raw` through `pull` exits 0 with a copy that starts again at the second FORMAT_DESCRIPTION: 3,142 of 6,942 bytes, 6 of 15 transactions, the `CREATE TABLE` among the lost ones. A client that is connected while it happens overwrites its own copy the same way. `mysqlbinlog --stop-position` with a position that is a transaction boundary on the source ends inside a transaction, which is rolled back: one transaction short, exit 0. A position-based replica started at a source coordinate past the second preamble receives nothing more and shows no error in its status (`pull` logs "invalid event code in event header"). After the position-mode variant one stored binlog holds two of the source's (15 transactions for 8), and `list` does not show the second. Against a running `pull` the plain re-announcement is accepted in GTID mode as well (`fetch` refuses it there): the rotation arrives on a live connection, the real ROTATE closes the binlog and the artificial one reopens it. In every variant the next start of `fetch` or `pull` fails for good ("unexpected next event position" or error 1236).

**Update (2026-11-17):** since upstream `4717df9` (PBS-80) this applies to position mode only. GTID mode now requires `replication.rewrite`, which names its own binlog files and does not append a second preamble, so the GTID case `reannounce_midstream` of `hostile_source_test` now passes, and the GTID-mode (non-rewrite) cases of `hostile_source_pull_test` no longer exist.

### Tests

`extra/qa/hostile_source_test.py`, case `reannounce` (added in `7746110`; Mondays in the nightly, position mode), listed in `extra/qa/nightly/qa_known_failures.txt`. Every case of that test now also requires that no stored binlog gets a second FORMAT_DESCRIPTION. In GTID mode the case passes, as `fetch` refuses the name; the GTID-mode sequence in the middle of a stream has no test. The replica run is case `doubled_preamble` of `extra/qa/replica_tamper_test.py` (since `299fec4`), which records the outcome and does not fail on it. Since `eb0194d`: `extra/qa/hostile_source_test.py`, case `reannounce_midstream` (gtid, Mondays in the nightly), a known failure of this ticket. Since `77aa813`: `extra/qa/damaged_binlog_consumers_test.py` (Fridays position, Sundays gtid), states `S1_reannounce` and `S1_midstream`, and the cases `reannounce` and `reannounce_midstream` of `extra/qa/hostile_source_pull_test.py`; known failures of this ticket.

@verified Verified on Linux (Ubuntu 24.04, GCC 14, the nightly's debug build of 2026-11-15; `pbt-init` @ `384d200` changes no product code after it, upstream main @ `2b18690`) with MySQL 8.4.8, 2026-11-16, in position mode. The GTID-mode variant in the middle of a stream reproduced on `eb0194d` (the third-pass update).
