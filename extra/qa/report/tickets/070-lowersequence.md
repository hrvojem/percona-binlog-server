---
number: 70
anchor: lowersequence
title: A binlog name with a lower sequence number from the source is stored, and the storage then refuses to open
type: Bug
component_line: security · binsrv (storage_core), operations (collector_context)
jira: PBS-158
jira_overview: PBS-158
status: open
status_text: Open
priority: Low
component: binsrv (storage_core), operations (collector_context)
related: PBS-131, PBS-105, PBS-141
reached: A compromised source, an attacker on an unverified connection (PBS-134), or a failover to a source with lower binlog numbers, on a storage whose first binlog is not `.000001`
---
### Summary

`storage_core::open_binlog()` creates any binlog name that is not yet in its list and appends it to `binlog.index` (`storage_core.cpp:287-313`); it does not compare the new name with the existing ones. On the next start, `collect_interrupted_purge_objects()` (the PBS-105/PBS-107 recovery) treats every object with the first binlog's base name and a smaller sequence number as the leftover of an interrupted purge (`storage_core.cpp:862-870`), even when `binlog.index` lists it, and `validate_binlog_index()` then fails with `binlog index contains a reference to a non-existing object`.

### Reproduction

1. The source purges its first three binlogs before PBS first fetches, so the storage starts at `binlog.000004` (the same follows a `purge_binlogs`).
2. The source runs `FLUSH BINARY LOGS` and a workload; the renaming proxy of `extra/qa/hostile_source_test.py` renames the next binlog to `binlog.000002`.
3. `fetch` through the proxy exits 0 and stores `binlog.000002`; `binlog.index` lists `binlog.000004`, `binlog.000002`.
4. The next `fetch` exits 1 with `binlog index contains a reference to a non-existing object`, and so does every later start. `list` exits 0 and shows only `binlog.000004`.

The same in position and in GTID mode.

### Impact

- The backup stops for good, and the run that caused it reports success. No stored data is deleted: the leftovers are removed only after validation, which fails first. `list` still works but hides that binlog.
- No attacker is needed: in GTID mode without rewrite, a failover to a source whose binlog numbers are lower than the first stored one does the same (see also PBS-141).
- A storage whose first binlog is `.000001` is not affected, since sequence number 0 is rejected.

### Expected behaviour

A binlog name that does not follow the last stored one is refused before anything is written; a binlog that `binlog.index` lists is never treated as a purge leftover.

### Suggested fix

- In `open_binlog()`, when creating, require the same base name with a higher sequence number than the last record (or a base name not yet in the storage, if base name changes are to stay supported).
- Make `collect_interrupted_purge_objects()` skip names that are in `binlog_records_`.

**Update (2026-11-16, fourth pass):** what readers of such a storage get (`damaged_binlog_consumers_test.py`, state `S5_lower_sequence`): `pull` and `fetch` refuse to start and `search_by_gtid_set` fails, which is visible. But `list` and `search_by_timestamp` answer success naming only `binlog.000004`, without `binlog.000002`, which holds the newest transactions (PBS-146</a>/PBS-149). The files themselves replay correctly in index order. A running `pull` creates and serves the binlog and fails at its next start.

**Update (2026-11-17):** repairing it by rebuilding `binlog.index` from a directory listing is a trap: the planted `binlog.000002` sorts first, `fetch` exits 0, `list` is clean, and the storage serves the source's later binlog under that name. Deleting the planted binlog alone leaves the ROTATE that names it at the end of the binlog before. What works: remove the planted binlog and its index line, cut that ROTATE off, set the binlog's `size`, then `fetch`.

### Tests

`extra/qa/hostile_source_test.py`, case `lower_sequence` (added in `7746110`; Mondays in the nightly, position mode), listed in `extra/qa/nightly/qa_known_failures.txt`. It fails the same way in GTID mode. Not added: the storage-level case in `tests/storage_property_test.cpp`. Since `77aa813`: state `S5_lower_sequence` of `extra/qa/damaged_binlog_consumers_test.py` and case `lower_sequence` of `extra/qa/hostile_source_pull_test.py`. Since `0442214`: `extra/qa/stuck_storage_recovery_test.py`, state `lower_sequence` (repairs R2, R6 and R6+R3 are known failures of this ticket).

@verified Verified on Linux (Ubuntu 24.04, GCC 14, the nightly's debug build of 2026-11-15; `pbt-init` @ `384d200` changes no product code after it, upstream main @ `2b18690`) with MySQL 8.4.8, 2026-11-16, in position and GTID mode.
