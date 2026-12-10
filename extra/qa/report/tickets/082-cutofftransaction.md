---
number: 82
anchor: cutofftransaction
title: A transaction cut off by a wrong `transaction_length` is stored although `fetch` fails: in rewrite mode the next run reports success without its rows, otherwise the storage is stuck for good
type: Bug
component_line: data loss · security · binsrv/events (reader_context), binsrv (storage)
jira: PBS-148
jira_overview: PBS-148
status: open
status_text: Open
priority: Medium
component: binsrv/events (reader_context), binsrv (storage)
related: PBS-143 (the destructor's flush), PBS-147
reached: A source or man in the middle that lowers `transaction_length` in a GTID event, in every replication mode
---
### Summary

The end of a transaction is taken from the `transaction_length` the source declares in the GTID event (`reader_context.hpp:74-78`, `reader_context.cpp:966-976`). When the declared length ends after the BEGIN event, the reader treats GTID + BEGIN as a complete transaction; the next event then "exceeds declared transaction length" and `fetch` exits 1. But the GTID has already been added to the storage's set (`storage.cpp:164`), and the storage destructor flushes up to that false boundary on the error path (`storage.cpp:68-78`). The storage now holds a transaction without its rows and says it has the GTID.

### Reproduction

GTID mode with rewrite. A proxy lowers `transaction_length` of the GTID event of transaction 7 so that it ends after BEGIN (CRC32 fixed).

- The attacked `fetch`: exit 1, "current event exceeds declared transaction length".
- The next `fetch`, without the proxy: exit 0. `rw.000003` holds GTID 7 as GTID + BEGIN only; `list` and `search_by_gtid_set` look healthy; the rows of transaction 7 are not in the storage and are never requested again.
- A MySQL 8.4.8 replica of `pull`: mysqld logs "GTID_LOG_EVENT … is not expected in an event stream in the middle of a DML", then `terminate called after throwing an instance of 'std::bad_alloc'` and aborts (signal 6), on every run.

Without rewrite the same stub is stored, but the next `fetch` fails with "unexpected next event position": the storage is stuck, which is at least visible.

### Impact

- One changed field on a connection without TLS verification makes the backup lose a transaction while later runs report success, and makes every MySQL replica fed from `pull` abort.
- The failed run did report an error; the damage is that the error path still records the GTID, so the failure is not retried.
- The mysqld abort is a MySQL server defect of its own and was not analysed.

### Expected behaviour

A transaction that turns out to be malformed is not recorded: the storage keeps neither its events nor its GTID, and the next run fetches it again. A transaction boundary is accepted only at an XID or COMMIT event, not from the declared length alone.

### Suggested fix

- Require the declared end of a transaction to coincide with a terminating event (XID_EVENT, or QUERY_EVENT `COMMIT` / a DDL), and refuse the stream otherwise.
- On an exception in the collector, do not flush the buffered events in the storage destructor (or flush only what was complete before the failing transaction).

**Update (2026-11-16, fourth pass):** wider than first written; priority raised to high (`extra/qa/truncated_transaction_test.py`, 38 cases per mode). **Every mode stores the stub.** In position mode and in GTID mode without rewrite, `fetch` and a running `pull` store it as well (and GTID mode records the GTID; `search_by_gtid_set` answers success for it). There the result is a storage that no later run can continue: every `fetch` and every start of `pull` exits 1 ("transaction group must start from one of the gtid log events" / "unexpected next event position"), so replicas are cut off until the files are repaired by hand. One changed field is a lasting denial of service; rewrite mode stays the silent case. **Any lie that ends at an event boundary works:** after the GTID alone, after BEGIN, after TABLE_MAP, after the first of two ROWS events, in a multi-statement transaction, on a DDL, and on a compressed transaction. A length that ends inside an event is refused cleanly in all modes. **With the stream ended after the false end** (an EOF packet), the attacked `fetch` itself exits 0 in all modes; in rewrite mode with the rest of the transaction removed there is no error anywhere. A running `pull` in rewrite mode survives the attack and keeps serving. **No honest fault does this:** connection drops after BEGIN or inside an event, read timeouts, SIGTERM, SIGKILL and a killed source never leave a partial transaction, in any mode, and six other kinds of damaged events in the middle of a transaction are flushed only up to the previous transaction. **Consumers of the stub** (GTID + BEGIN followed by the next GTID): MySQL 8.4.8 and 9.7.2 replicas abort, position-based ones too; an 8.0.45 replica silently skips the transaction (8 rows short, both threads `ON`, warnings MY-010443 / MY-010590 in its log only); `mysqlbinlog --skip-gtids | mysql` exits 0 without the rows, and without `--skip-gtids` stops with ERROR 1568. A stub that includes a ROWS event makes the applier hang instead (STOP REPLICA does not return). **The abort is a MySQL server defect of its own:** it reproduces without Percona Binlog Server, from a real 8.4.8 or 9.7.2 source whose binlog was edited offline to GTID, BEGIN, GTID, BEGIN, TABLE_MAP, WRITE_ROWS, XID (positions and CRC32 corrected): the replica logs MY-010443 and MY-010590, then `std::bad_alloc` and signal 6, within a second. The next GTID has to be in the same binlog file. The reproducer (`cut_binlog.py`, the binlogs and the crash logs) is in `~/ws/qa/sec3/c/keep/` on the QA host; the stack is not symbolized.

**Update (2026-11-17):** re-checked on the build with upstream `4717df9` (rewrite mode mandatory in GTID mode) and on other versions. With rewrite mandatory, GTID mode always shows the silent outcome (the next run exits 0 without the rows); the stuck outcome remains in position mode. The storage side is identical with MySQL 8.0.45, 9.7.2 and Percona Server 8.4.11 and 9.7 as the source, with tagged GTIDs on 9.7, and on S3 storage (the stub and its GTID reach the bucket). The replica side differs: 9.7.2 and both Percona Servers abort like 8.4.8; an 8.0.45 replica logs two warnings and skips the transaction (64 of 72 rows, no error), and `STOP REPLICA` then never returns. No repair of the last binlog removes the stub once a later `fetch` has rotated past it; deleting from the damaged binlog on and fetching again does.

### Tests

Since `eb0194d`: `extra/qa/rewrite_attack_test.py`, case `source_length_smaller`, a known failure of this ticket. A length that is too large is refused cleanly (`source_length_larger` passes). Since `77aa813`: `extra/qa/truncated_transaction_test.py` (Wednesdays position, Fridays gtid, Sundays gtid with rewrite): 14 of 38 cases fail in each mode, known failures of this ticket; `--replica-crash` adds the replica matrix and the MySQL-only reproducer. Also case `length_smaller` of `hostile_source_pull_test.py` and state `S3_length_smaller` of `damaged_binlog_consumers_test.py`. Since `0442214`: `truncated_transaction_test.py --storage s3` (Wednesdays, gtid, cases `gtid/<case>/s3`) and state `cutoff_stub` of `stuck_storage_recovery_test.py`.

**Update (2026-12-07): worse in rewrite mode after PBS-165.** Since the merge of `7bf911f` a new start of `fetch` opens a new binlog, so the transaction after the cut-off one starts the next file. A consumer then meets a dangling BEGIN followed by a FORMAT_DESCRIPTION and rolls it back without an error. Before the merge it stopped with one. In `damaged_binlog_consumers_test gtid/S3_length_smaller`, `mysqlbinlog | mysql`, GTID replicas (4 workers, 1 worker, partway) and the resumed replica end with 64 of 72 rows and no error. The stub also lands in `binlog.000002` instead of `binlog.000001`, so `stuck_storage_recovery_test gtid/cutoff_stub` R3 and R5-before now apply and leave it in place as R1, R2 and R9 do.

@verified Verified on Linux (Ubuntu 24.04, the nightly's debug build of 2026-11-15; harnesses of `pbt-init` @ `eb0194d`) with MySQL 8.4.8, 2026-11-16. GTID mode with rewrite, file storage; the behaviour without rewrite from one run of a variant of the case. Position mode was not run.
