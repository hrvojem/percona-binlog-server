---
number: 88
anchor: gtidgapgrowth
title: Transactions with gapped GTIDs make a rewrite-mode storage grow quadratically until `list` and `fetch` can no longer open it
type: Bug
component_line: resource exhaustion · security · operations (collector_context), binsrv (storage_core)
jira: PBS-164
jira_overview: PBS-164
status: open
status_text: Open
priority: High
component: operations (collector_context), binsrv (storage_core)
related: PBS-135, PBS-131, PBS-163
reached: GTID mode (always rewrite mode since `4717df9`); a source or man in the middle that sends many GTIDs with gaps
---
### Summary

In rewrite mode every binlog PBS starts begins with a PREVIOUS_GTIDS_LOG event generated from the storage's whole GTID set (`src/operations/collector_context.cpp:415-417`), and the metadata of every binlog holds a full `previous_gtids` (`storage_core.hpp:78`), all of which are loaded at start (`storage_core.cpp:1278`). Each gap in the GTID numbering adds an interval to that set. Once the event alone is larger than `rewrite.file_size`, the rotation test (`collector_context.cpp:354-355`) starts a new binlog for every transaction, each carrying the whole set again.

### Reproduction

A proxy sends one-row transactions whose GTIDs skip every second number; `file_size` 4K.

<table>
        <thead><tr><th>Gapped transactions</th><th>Stream</th><th>Storage</th><th><code>fetch</code> memory</th><th><code>list</code></th></tr></thead>
        <tbody>
          <tr><td>1,200 (debug build)</td><td>0.4 MiB</td><td>14 MiB, 1,011 binlogs</td><td>63 MiB</td><td>147 MiB, 7.5 s</td></tr>
          <tr><td>3,000 (release)</td><td>0.9 MiB</td><td>90 MiB</td><td>293 MiB</td><td>842 MiB</td></tr>
          <tr><td>6,000 (release)</td><td>1.8 MiB</td><td>362 MiB, 5,811 binlogs</td><td>1.12 GiB</td><td>fails with <code>std::bad_alloc</code> at 3 GiB</td></tr>
        </tbody>
      </table>

The 6,000 transactions take under a second to send and 8 minutes to store. Afterwards every start of `fetch` needs 1.12 GiB and 13 s before it does anything. With `file_size` 64K the same stream gives 203 MiB of storage and a `list` of 1.9 GiB and 150 s.

### Impact

- About 2 MiB of stream from whoever can play the source leaves a storage that is 200 times larger and that the tools need gigabytes of memory to open; with more gaps they cannot open it at all. The cost stays after the attack: every later `list`, `fetch` and `pull` start pays it. Purging as a remedy was not tried.
- An honest source does not produce thousands of gaps, but a setup with many source UUIDs or tags over time grows the same set more slowly.

### Expected behaviour

The size of a stored binlog and the memory needed to open a storage do not grow with the number of intervals in the GTID set times the number of binlogs.

### Suggested fix

- Do not count the generated preamble against `file_size` when deciding to rotate, so a large set cannot force one binlog per transaction.
- Limit the number of intervals accepted from a source (PBS-135 asks the same for replicas), and store `previous_gtids` once per binlog on disk without keeping every copy in memory.

### Tests

Since `0442214`: `extra/qa/resource_exhaustion_test.py`, case `gtid_gaps` (1,200 transactions in the default run), a known failure of this ticket.

@verified Verified on Linux (Ubuntu 24.04, GCC 14, debug builds: the nightly's of 2026-11-15 and the merge of upstream `4717df9`; harnesses of `pbt-init` @ `0442214`) with MySQL 8.4.8, 2026-11-17. The 3,000 and 6,000 rows are from the release build of 2026-11-15, run once each. Novelty relative to PBS-135 and the `gtid_bloat` case of PBS-131: a different path (many small transactions, the generated event), same family.
