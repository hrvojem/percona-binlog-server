---
number: 89
anchor: appendbehindrotate
title: In rewrite mode, after an interrupted rotation the next `fetch` appends transactions behind the closing ROTATE of the previous binlog
type: Bug
component_line: data integrity · operations (collector_context), binsrv (storage_core)
jira: PBS-165
jira_overview: PBS-165
status: partly
status_text: Partly fixed (PBS-165 parts 1–2)
article_status: Open; partly fixed upstream in `cb2e46c` and `aaa11e9` (PBS-165 parts 1–2), merged as `7bf911f`
priority: Medium
component: operations (collector_context), binsrv (storage_core)
related: PBS-81, PBS-144, PBS-80
reached: GTID mode (always rewrite mode since `4717df9`); `fetch` or `pull` killed during a rotation, or the last binlog deleted as a repair
---
### Summary

On the first event after a start, the collector takes `storage_->get_current_binlog_name()` as the binlog to continue (`src/operations/collector_context.cpp:354-376`) without checking that this binlog was already closed by the ROTATE it wrote at `378-388`. After an interrupted rotation the start-up recovery removes the empty next binlog (`collect_interrupted_rotation_objects`, `storage_core.cpp:761-840`), which makes the closed binlog the last one, and the next transaction is appended after its ROTATE. The size test for a rotation applies only when the context is not fresh, so where a transaction lands also depends on where earlier runs were interrupted.

### Reproduction

1. The state the README calls an interrupted binlog rotation: `binlog.000006` holds only the magic, its metadata says size 4, it is not in `binlog.index`; `binlog.000005` ends with its ROTATE.
2. `fetch` exits 0 and logs three warnings ("left after an interrupted binlog rotation", "removed 2 storage object(s) left after improper shutdown").
3. `binlog.000005` now reads: … Xid, `Rotate to binlog.000006`, **the transaction with GTID 12**, `Rotate to binlog.000006` again. `list` is clean and `search_by_gtid_set` succeeds.
4. With a real kill: a rewrite-mode `fetch` (`file_size` 2K, 60 transactions) killed with SIGKILL at random moments left the last indexed binlog closed by a ROTATE in 22 of 40 kills, and each time the next `fetch` exited 0 and stored a transaction behind it. No transaction was lost by GTID.

### Impact

- A binlog MySQL would never write. Consumers that follow GTIDs cope: an auto-position replica of `pull` and `mysqlbinlog` end with the source's data, and a `--raw` copy carries the malformed file on.
- A position-based replica that stood at the start of the next binlog (where it is after receiving the ROTATE) never gets the transaction behind the ROTATE: it ended with 104 of 112 rows and no error. That replica was placed with CHANGE REPLICATION SOURCE, not carried across a real crash.
- The same happens when an operator deletes the last binlog of a rewrite-mode storage and fetches again, and refetched transactions then land at other positions than before: a replica pointed at the old end of the storage reports no error and receives nothing more. So in rewrite mode the obvious repair is never clean (the QA README has the repairs that are).

### Expected behaviour

A binlog that ends with a ROTATE is never appended to; the collector starts the binlog that ROTATE names. Where a transaction is stored does not depend on restarts.

### Suggested fix

- At start, when the last stored binlog ends with a ROTATE (or STOP), open the next binlog before storing anything; keep the empty next binlog of an interrupted rotation and complete the rotation instead of removing it.
- Apply the `file_size` rotation test to the first transaction after a start as well.
- Answer a dump from a position that is not an event boundary with error 1236 (PBS-112), so a position-based replica fails loudly.

### Tests

Since `0442214`: `extra/qa/stuck_storage_recovery_test.py` (Fridays in the nightly, gtid; 147 lines, 45 fail): the states `interrupted_rotation`, `tail_deleted`, `tail_deleted_index_too`, `short_tail` and `healthy` with the repairs that delete or re-list the last binlog are known failures of this ticket. The random-kill run was a scratch script, not part of the test.

### Update (2026-12-07): partly fixed by PBS-165 parts 1–2

Upstream `cb2e46c` and `aaa11e9`, merged into `pbt-init` as `7bf911f`, change what a start does in rewrite mode: if the last binlog holds events, the run opens a new binlog; if it holds only the magic (an interrupted rotation), the run continues it; a clean stop writes a STOP event. Nothing is appended behind a ROTATE any more. Re-checked on the merged debug build with MySQL 8.4.8:

- `kill_point_test --mode gtid`: all five kill points pass (before: `create_next` and two more failed). The TLA+ model `PbsListenerGtid` (`listener_gtid_split`) passes with the new start rule.
- `stuck_storage_recovery_test gtid/interrupted_rotation` and its repairs R1, R3, R4, R4+R3 and R5-before pass.

Still open: where a transaction is stored depends on how many times `fetch` started. A repair that fetches again therefore stores transactions at other positions than before. This affects truncating the tail (R3), deleting it (R2), replacing it with a stub (R9), and fetching into a new storage (R7). With the fix this happens in more states than before: `healthy`, `short_tail`, `gtid_claims_extended`, `gtid_size_lowered`, `source_reset_longer`, `tail_deleted` and `tail_deleted_index_too`, 20 cells that passed before the merge. A replica that followed `pull` by file and position, `binlog.000006:2081`, is pointed past the end of the shortened binlog. It reports no error and stays at 96 of 112 rows. GTID consumers and `mysqlbinlog` are not affected. The answer for that replica is still PBS-112 (error 1236 for a position that is not an event boundary).

@verified Verified on Linux (Ubuntu 24.04, GCC 14, debug builds: the nightly's of 2026-11-15 and the merge of upstream `4717df9`; harnesses of `pbt-init` @ `0442214`) with MySQL 8.4.8, 2026-11-17. File storage, both builds with identical results (9 of 40 kills on the older build). The cause of the silent stall inside `pull` for a position that is no longer an event boundary was not analysed. S3 storage was not run.
