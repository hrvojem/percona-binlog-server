---
number: 26
anchor: emptyresume
title: A client resuming from a position is disconnected when it connects before PBS has pulled anything
type: Bug
component_line: operations (replication source) · follow-up to PBS-91
jira: PBS-96
jira_overview: PBS-96
status: open
status_text: Closed in Jira, still reproduced
priority: Medium
component: operations (sender_context)
related: PBS-91 (`0f56bd6`)
reached: COM_BINLOG_DUMP to `pull` at a position other than 4, while the storage is still empty (PBS just started)
field_order: Status|Priority|Component|Jira|Related
field.Jira: PBS-96
---
### Summary

PBS-91 (`0f56bd6`) made `storage_core::fetch_event_block()` report an empty storage as EOF instead of an error, so that a client whose COM_BINLOG_DUMP arrives before the collector has stored anything keeps polling until the binlog appears. That fixes the request at position 4 only. A request at any other position takes a different path: `sender_context` starts in the `start_from_offset` state, and `handle_start_states()` first calls `fetch_fde_from_storage()` to read the binlog's FORMAT_DESCRIPTION event. On an empty storage that fetch now succeeds with an empty buffer, which is shorter than a common header, so `fetch_fde_from_storage()` returns `false`, `get_event()` fails, and `handle_binlog_dump_command()` logs `failed to fetch next event block` and closes the connection: the failure PBS-91 describes, on the position-based path.

This is not a regression: before PBS-91 the same request failed one step earlier, in the storage.

### Reproduction

1. Create a `sender_context` on an empty storage for `binlog.000001` at position 127 (the end of the FORMAT_DESCRIPTION event the binlog will start with), as `handle_binlog_dump_command()` does for a COM_BINLOG_DUMP with that name and position.
2. Call `get_event()`: it returns `false` instead of EOF (`true` with an empty event).
3. For comparison, the same request at position 4, with or without a binlog name, returns EOF until the binlog is written and then streams it from the beginning.

Through `pull` this corresponds to, for example, `mysqlbinlog --read-from-remote-server --stop-never --start-position=<N> binlog.000001` started right after `binlog_server pull`, before the collector receives the first ROTATE from the source.

### Impact

- A client that resumes from its last position (a replica repointed at a freshly started Binlog Server, or `mysqlbinlog --stop-never` restarted with `--start-position`) is disconnected during PBS startup, instead of waiting for the data. `mysqlbinlog` exits; a client that retries succeeds only once the storage holds the binlog.
- A non-blocking dump gets a closed connection instead of an EOF packet.
- The window is short (from PBS start until the first ROTATE from the source is stored), as in PBS-91, and grows when the collector is slow to connect to the source.

### Expected behaviour

A request at any position behaves like one at position 4 while the storage is empty: EOF (and polling, for a blocking dump) until the binlog exists, then the artificial ROTATE and FORMAT_DESCRIPTION events and the events from the requested position. Once the storage holds binlogs, a request for a binlog that is not there still fails, as today.

### Suggested fix

In `fetch_fde_from_storage()` (or `handle_start_states()`), treat an empty buffer returned for an empty storage as EOF: return `true` with an empty event and stay in the `start_from_offset` state, so the next call tries again. Keep returning `false` for a binlog that exists but is shorter than a FORMAT_DESCRIPTION event (truncated or corrupt).

### Tests

- `tests/sender_context_property_test.cpp`: `EmptyStorageIsPolledUntilTheBinlogArrivesFromPosition` polls a reader on an empty storage 1 to 5 times at a generated event boundary, then writes the binlog and requires the artificial ROTATE (with the requested position), an artificial FORMAT_DESCRIPTION and the remaining events byte for byte. It fails in every run today, shrinking to a binlog holding only its FORMAT_DESCRIPTION event and a request at position 127: `poll 1 of an empty storage, resuming at position 127, failed instead of reporting EOF`.
- The position-4 counterpart, `EmptyStorageIsPolledUntilTheBinlogArrives`, passes with PBS-91 and fails without it (checked by restoring the pre-PBS-91 rule).
- The MTR test added with PBS-91, `rs_blocking_dump_empty_storage`, dumps from position 4 only. A copy that passes `--start-position` would cover this end to end.

### Addendum (2026-10-14): a binlog that holds only the magic

The same failure happens one step later, after the collector has created the binlog but before it has flushed anything into it, so the file holds only the 4-byte binlog magic. `fetch_fde_from_storage()` then gets an empty buffer for an existing binlog, which is shorter than a common header, and returns `false`. The suggested fix above keeps returning `false` for "a binlog that exists but is shorter than a FORMAT_DESCRIPTION event", which would leave this case failing. A binlog of exactly 4 bytes should also be treated as "not yet": EOF and another attempt on the next call. A binlog that is longer than 4 bytes but shorter than a FORMAT_DESCRIPTION event is still corrupt.

Without checkpointing the window lasts from the rotation until the next flush (usually the next rotation), so it is far longer than the startup window above.

Test: `MagicOnlyBinlogIsPolledUntilItsEventsArrive` in `tests/sender_context_property_test.cpp` opens a binlog without writing to it, polls a reader 1 to 5 times from the beginning or from a generated position, then writes the events and requires them byte for byte. The from-beginning case passes; the from-position case fails on its second run, shrinking to `poll 1 of a binlog holding only the magic, starting at position 127, failed instead of reporting EOF`.

**Update (2026-10-26):** the addendum case is fixed by PBS-29 part 1 (`c31c880`): the reworked sender returns `waiting` while the binlog holds only the magic, and `MagicOnlyBinlogIsPolledUntilItsEventsArrive` passes in every run. The main case (an empty storage, resuming from a position) still fails: `poll 1 of an empty storage, resuming at position 127, failed instead of reporting EOF`. For a named binlog at position 4 on an empty storage, see PBS-111.

**Update (2026-12-04, Jira):** PBS-96 was closed as Cannot Reproduce (reworked in an `indexed_event_block` refactoring). The nightly still reproduces it every night: `sender_context_property_test`, case `EmptyStorageIsPolledUntilTheBinlogArrivesFromPosition`. PBS-111 has since made it the intended behaviour for a client that names a binlog; this case resumes from a position on an empty storage, which needs the same decision.

@verified Verified on Linux (Ubuntu 24.04, GCC 14, debug build) with the property test, on upstream main @ `fd8a2d5`, and again after merging upstream main @ `c31c880`. Not yet reproduced end to end with `mysqlbinlog` against `pull`.
