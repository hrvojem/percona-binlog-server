---
number: 81
anchor: rewritegtidunchecked
title: In rewrite mode nothing checks incoming GTIDs against the stored ones: edited metadata or a hostile source makes `fetch` skip or duplicate transactions with exit 0
type: Bug
component_line: data loss · security · operations (collector_context), binsrv (storage_core, rewriter)
jira: PBS-147
jira_overview: PBS-147
status: partly
status_text: Partly fixed (PBS-180)
article_status: Open; partly fixed by `b626301` (PBS-180)
priority: Medium
component: operations (collector_context), binsrv (storage_core), binsrv/events (rewriter, reader_context)
related: PBS-126 (stored metadata is not authenticated), PBS-137, PBS-141
reached: GTID mode with `replication.rewrite`; someone who can write the storage (no key needed), or a hostile source / man in the middle
---
**Update (2026-12-01): partly fixed upstream, as a side effect.** Upstream `b626301` (PBS-180, transaction dependencies in rewrite mode) translates each remote `sequence_number` / `last_committed` pair with a new `transaction_dependency_translator`, which refuses a `sequence_number` that does not increase within a remote binlog file. A transaction sent twice repeats its `sequence_number`, so `rewrite_attack_test` `source_gtid_twice` now passes: the attacked `fetch` exits 1 ("remote sequence_number does not increase within the remote binlog file") and the next honest `fetch` completes the storage (all 12 GTIDs once; a replica has the source's rows). GTIDs are still not compared with the stored set: `source_gtid_swapped` and `source_gtid_other_uuid` still store what they are sent with exit 0, the metadata edits of `added_gtids` / `previous_gtids` still skip or repeat transactions, and a duplicate sent with a fresh `sequence_number` would still be stored (from the code). Re-checked on `pbt-init` @ `a2ea70c` (debug build, MySQL 8.4.8); the known-failure entry of `source_gtid_twice` is removed (`1eef668`).

### Summary

On resume, `fetch` / `pull` ask the source for everything not in `previous_gtids` + `added_gtids` of the last binlog's metadata (`src/binsrv/storage_core.hpp:313-333`, used at `src/operations/collector_context.cpp:242-251`). Without rewrite, a wrong set is caught by the position check in `reader_context.cpp:907-921` ("unexpected next event position"), because the source's positions no longer match the stored file. In rewrite mode the rewriter stamps every event with the storage's own position (`collector_context.cpp:367-370`, `422-428`; `rewriter.cpp:57-75`), so that check always holds, and nothing else compares a GTID that arrives with what is already stored.

### Reproduction: edited metadata

Encrypted storage, `file_size` 2K, four binlogs; the last, `rw.000004`, has `previous_gtids` 1-7 and `added_gtids` 8-9. Edit `rw.000004.json`, let the source commit GTIDs 10-12, run `fetch`. Every run exits 0 with no error or warning, and `list` looks healthy.

<table>
        <thead><tr><th>Edit</th><th>Stored afterwards</th><th>Replica of <code>pull</code> (auto-position)</th></tr></thead>
        <tbody>
          <tr><td><code>added_gtids</code> 8-9 → 8-11</td><td>1-9 and 12: transactions 10 and 11 are never requested</td><td>GTID_EXECUTED 1-9:12, 70 rows for the source's 82</td></tr>
          <tr><td><code>previous_gtids</code> 1-7 → 1-7:10-11</td><td>the same</td><td>the same</td></tr>
          <tr><td><code>added_gtids</code> emptied, cut to 8, or put under another UUID</td><td>transactions 8-9 (or 9) stored twice; a foreign UUID is carried into every later PREVIOUS_GTIDS_LOG</td><td>equal to the source (it skips GTIDs it has)</td></tr>
          <tr><td><code>previous_gtids</code> emptied</td><td>transactions 1-7 stored twice; the next binlogs start with PREVIOUS_GTIDS_LOG <code>8-9</code>, <code>1-3:8-9</code>, …</td><td>equal to the source</td></tr>
          <tr><td><code>added_gtids</code> of the older <code>rw.000002</code> emptied (was 4-5)</td><td>complete</td><td>a replica that already has 1-3 is served from <code>rw.000003</code> and ends with 1-3:6-12, no error; <code>search_by_gtid_set</code> answers that the set cannot be covered</td></tr>
        </tbody>
      </table>

### Reproduction: hostile source

A proxy between the source and `fetch` (no TLS verification) changes the stream; `fetch` exits 0 each time.

- A transaction sent twice is stored twice (13 transactions for 12 GTIDs).
- Two transactions swapped (two UPDATEs of the same rows) are stored in that order; the replica has all 12 GTIDs and different row data.
- A transaction under another server UUID is stored; the real one is fetched later, and the replica stops with error 1062 at 56 of 72 rows.

Without rewrite the first two are refused by the position check (exit 1) and the third by the next honest `fetch`.

### Impact

- Anyone who can write the storage directory or bucket, without any key, can make the backup drop chosen future transactions: they add the GTIDs to the metadata before the source commits them. Every run reports success, and the transactions are never fetched because the metadata says they are there. This is the worst outcome for a backup tool.
- Duplicated transactions are tolerated by a GTID replica but not by `mysqlbinlog | mysql` replay with GTIDs skipped or by position-based tools (not tried).
- A man in the middle can forge row content anyway, so the hostile-source part is lost defence in depth; the metadata part needs no network position at all.

### Expected behaviour

A GTID that arrives is checked against the set the storage holds: one already stored, or out of order within its UUID, is refused. The resume set is derived from, or verified against, the stored events, not from an unauthenticated metadata member alone.

### Suggested fix

- In `collector_context`, refuse a GTID that is already in the storage's set (both modes; today only positions protect the non-rewrite mode).
- On start-up in rewrite mode, compare the last binlog's `added_gtids` with the GTID events in the file (it is read for recovery anyway), and each binlog's PREVIOUS_GTIDS_LOG with the sets of the binlogs before it.
- Authenticate the metadata (the fix of PBS-126) so that the sets cannot be edited without the key.

**Update (2026-11-16, fourth pass):** every recovery path was checked against these storages (`damaged_binlog_consumers_test.py`) and a running `pull` (`hostile_source_pull_test.py --rewrite`). **Swapped transactions:** every consumer ends with other row values than the source and no error: `mysqlbinlog | mysql` with and without `--skip-gtids`, a position replica, GTID replicas from empty and from part way, one applier worker, MySQL 8.0.45 and 9.7.2; GTID_EXECUTED equals the source's. **A transaction under another UUID:** with a keyed table the applier stops with error 1062; with a table without a key every consumer applies the transaction twice (32 rows for 24). **Stored twice:** GTID-aware consumers skip the copy; `mysqlbinlog --skip-gtids | mysql` duplicates the rows on a keyless table. **GTIDs added to the metadata:** every consumer lacks the 12 rows; `list` shows a set the file does not hold, and `search_by_gtid_set` for one of the missing GTIDs answers success with that file. A running `pull` never stops on any of these, and also stores again a transaction it already has when the source replays it after a reconnect (refused without rewrite).

**Update (2026-11-17):** upstream `4717df9` makes rewrite mode mandatory in GTID mode, so this ticket now applies to every GTID-mode storage. Re-run on that build with the same results. Repairs were tried on the two metadata variants (`stuck_storage_recovery_test.py`): setting the last binlog's `added_gtids` back to what the file holds, before the next `fetch`, makes PBS fetch exactly the missing transactions. Once a newer binlog exists whose `previous_gtids` carry the claim, the missing transaction is never fetched again (the resume set comes from the last binlog's metadata only, `storage_core.hpp:314-333`), and only a fresh storage helps. Tagged GTIDs on MySQL 9.7 behave the same.

### Tests

Since `eb0194d`: `extra/qa/rewrite_attack_test.py` (gtid, Wednesdays in the nightly; 49 cases, 18 fail): `source_gtid_twice`, `source_gtid_swapped`, `source_gtid_other_uuid`, `storage_tail_added_*`, `storage_tail_previous_*` and `storage_older_added_emptied` are known failures of this ticket. The hostile binlog names of PBS-131, PBS-144 and PBS-158 have no effect in rewrite mode (10 cases pass): the source's ROTATE events are dropped. Since `77aa813`: states `S2_*` of `extra/qa/damaged_binlog_consumers_test.py` and the cases `gtid_twice`, `gtid_swapped`, `gtid_other_uuid` and `replay_after_reconnect` of `hostile_source_pull_test.py --rewrite`; known failures of this ticket. Since `0442214`: `extra/qa/stuck_storage_recovery_test.py`, states `gtid_claims_extended` and `gtid_size_lowered`.

@verified Verified on Linux (Ubuntu 24.04, the nightly's debug build of 2026-11-15; harnesses of `pbt-init` @ `eb0194d`) with MySQL 8.4.8, 2026-11-16. File storage; the same results on the ASan and UBSan builds, without sanitizer reports. That the edits are refused without rewrite is from `metadata_tamper_test.py`; `storage_older_added_emptied` was not run without rewrite. S3 storage and tagged GTIDs were not run.
