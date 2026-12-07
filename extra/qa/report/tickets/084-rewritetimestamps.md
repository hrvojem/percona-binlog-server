---
number: 84
anchor: rewritetimestamps
title: In rewrite mode the generated events carry the time of the fetch, so `mysqlbinlog --stop-datetime` can stop before any transaction and exit 0
type: Bug
component_line: wrong result · operations (event_generation_helpers)
jira: PBS-151
jira_overview: PBS-151, tracked as PBS-132
status: fixed
status_text: Fixed upstream (PBS-132)
article_status: Fixed upstream in `2b818b5` (PBS-132, #245), merged into `pbt-init` as `7bf911f`
priority: Medium
component: operations (event_generation_helpers, collector_context)
related: PBS-104 (the same clock stamps), PBS-77
reached: A storage written in rewrite mode by a `fetch` / `pull` that ran later than the transactions it stored; point-in-time recovery with `--stop-datetime`
---
### Summary

In rewrite mode PBS writes its own FORMAT_DESCRIPTION, PREVIOUS_GTIDS_LOG and ROTATE events and stamps them with its own clock at the time it writes them (`src/operations/event_generation_helpers.cpp:49`, `93`, `118`, `150`), while the transactions keep the source's commit times. A binlog fetched after the fact therefore starts with events that are newer than the transactions that follow them. `mysqlbinlog --stop-datetime=T` stops at the first event (other than a FORMAT_DESCRIPTION) whose time is at or after `T`: with `T` between the transactions and the fetch, that is the generated PREVIOUS_GTIDS_LOG at the top of the first file.

### Reproduction

1. A source commits four transactions at 20:50:05. `fetch` in GTID mode with rewrite runs at 20:50:07: the generated events in the stored binlogs have time 20:50:07 and server id 4242.
2. `mysqlbinlog --stop-datetime='20:50:06' rw.000001 rw.000002 … | mysql`: both exit 0, nothing is printed, and the target server does not even have the table. The same command on the source's own binlog applies all four transactions.

No attacker and no fault is involved. With one fetch after all transactions it happens every time; when fetches and transactions interleave it depends on the timing.

### Impact

- The standard point-in-time recovery command applies nothing, or stops early, and reports success. A periodic `fetch` (cron) always runs after the transactions it stores, so every file it starts is affected for stop times before that run.
- `search_by_timestamp` is not affected: it uses the transactions' times recorded in the metadata (it decides from `min_timestamp`, which is the first transaction's time; `purge_search_tamper_test gtid/clean_timestamp_boundaries` passes on 2026-11-17 although `max_timestamp` is the fetch time).

### Update (2026-11-25): it also turns a crash into AES-CTR keystream reuse

Because the ROTATE that rewrite mode writes at the end of a file takes PBS's clock, the copy written after a restart differs from the one a killed `pull` left unrecorded. On an encrypted storage that difference lands under the same keystream: PBS-104 reproduced it this way under the Shadow simulator (5 differing bytes, the timestamp's low byte and the CRC32). Taking the generated events' timestamps from the source's events, as suggested here, would also close this path of PBS-104.

### Expected behaviour

Time-based tools give the same result on a rewritten storage as on the source's binlogs.

### Suggested fix

- Stamp generated events with a time that cannot cut a replay short: the timestamp of the last stored event (or of the transaction that follows) instead of the wall clock, or 0 for the events MySQL itself treats as artificial.
- Document the limitation next to `replication.rewrite` until then.

**Update (2026-11-17):** since upstream `4717df9` (PBS-80) made `replication.rewrite` mandatory in GTID mode, this affects every GTID-mode storage. It also shows in the metadata: the `max_timestamp` of every closed binlog (`binlog.NNNNNN.json`, and in the `list` output) is the time of the fetch instead of the time of its last transaction (`purge_search_tamper_test` `gtid/clean_metadata`, 2026-11-17: all five closed binlogs reported the same fetch-time `max_timestamp`). The `mysqlbinlog --stop-datetime` effect now appears in every GTID-mode state of `damaged_binlog_consumers_test`, not just the rewrite ones.

**Update (2026-11-18):** the generated FORMAT_DESCRIPTION and PREVIOUS_GTIDS_LOG events also set `min_timestamp` from PBS's clock (`event_generation_helpers.cpp:93,118,150`; `storage::write_event` adds every event's time to the range, `storage.cpp:152`). With PBS's clock a day behind the source's (libfaketime on the binlog_server process only), `min_timestamp` of every stored binlog was the fetch time minus a day, and 7 of 11 `search_by_timestamp` probes were wrong: an hour before the first transaction returned all three binlogs instead of "too old". With PBS a day ahead, only `max_timestamp` moved. In position mode the stored files are the source's and every probe was right.

### Tests

Since `77aa813`: `extra/qa/damaged_binlog_consumers_test.py` (Sundays in the nightly, gtid), cells `S6_large_transaction/C2_replay_stop_datetime` and `S6_gtid_intervals/C2_replay_stop_datetime`, known failures of this ticket; the same cell of the rewrite control state depends on timing. Since `dedc322`: `extra/qa/clock_test.py --mode gtid`, cases `skew/*`, `tz/zones`, `future/y2100` and `future/y2106`, known failures of this ticket.

**Update (2026-12-04, Jira):** PBS-151 was closed as a duplicate of PBS-132 ("Incorrect max_timestamps are written for binary logs in rewrite"), which is open.

**Update (2026-12-07): fixed upstream** by `2b818b5` (PBS-132, #245), merged into `pbt-init` as `7bf911f`. The generated FORMAT_DESCRIPTION and PREVIOUS_GTIDS_LOG now take the time of the first event of the transaction that opens the binlog, and the closing ROTATE and the STOP the time of the binlog's last event. Re-checked on the merged debug build with MySQL 8.4.8 in GTID mode: every `C2_replay_stop_datetime` cell of `damaged_binlog_consumers_test` (12 states), `clock_test` `skew/*`, `tz/zones`, `future/y2100` and `future/y2106`, and `purge_search_tamper_test gtid/clean_metadata` (plain and encrypted storage) pass. Their known-failure entries were removed. `clean_metadata` needed one harness change: since PBS-165 the last binlog ends with PBS's STOP event, 23 bytes the source's binlog does not have.

@verified Verified on Linux (Ubuntu 24.04, the nightly's debug build of 2026-11-15; harnesses of `pbt-init` @ `77aa813`) with MySQL 8.4.8, 2026-11-16. GTID mode with rewrite, file storage; the event times read from the stored binlogs with `mysqlbinlog`. Why `mysqlbinlog` stops there is from its documented behaviour, not from its code.
