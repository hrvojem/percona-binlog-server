---
number: 25
anchor: sourcechange
title: A storage does not record its source, so a reset source wedges it and a different source silently corrupts it
type: Bug
component_line: binsrv (storage), operations (collector)
jira: PBS-141
jira_overview: PBS-141
status: open
status_text: In progress (Jira)
priority: Medium
component: binsrv (storage_metadata), operations (collector_context)
reached: RESET BINARY LOGS on the source, or pointing `fetch` at a different server (a failover), against an existing storage
---
### Summary

A storage is keyed only on the binlog file name and the offset reached in it. The storage metadata (`storage_metadata.hpp`) records just `version`, `mode` and `encryption`: nothing identifies the source server (no `server_uuid`) or the binlog lineage (no generation or reset marker). So `fetch` cannot tell a continuation of the same source from a source whose binlog sequence has restarted, or from a different server that happens to use the same binlog names. Two routine events then go wrong:

- **The source resets its binary logs.** After `RESET BINARY LOGS AND GTIDS` (or `RESET MASTER`) the source starts a new, unrelated `binlog.000001`. `fetch` still thinks it must resume `binlog.000001` at the old offset, which is past (and different from) the new file, and exits 1 at every run - the storage is wedged and can make no further progress without being wiped by hand.
- **The source is replaced by a different server.** After a failover, pointing `fetch` at a promoted replica (a different `server_uuid`, its own `binlog.000001`) on the same host and port, `fetch` does not notice the server changed. When the new `binlog.000001` reaches the stored offset it exits 0 with no error, while the stored `binlog.000001` still holds the *old* server's bytes - a silently wrong backup.

### Reproduction

`extra/qa/source_change_test.py` fetches a source into a storage, then changes the source and fetches again. On MySQL 8.4.8:

- **reset:** after `RESET BINARY LOGS AND GTIDS`, `fetch` exits 1 ("binlog storage initialized at \"binlog.000001\":63818" while the source's `binlog.000001` is now 63554 bytes), and the stored `binlog.000001` differs from the source's from byte 4 on. It never recovers.
- **identity:** with a second server (`server_uuid` `d06bf668-...` vs the first's `c069942e-...`), `fetch` exits 0, but the stored `binlog.000001` (the first server's) differs from the second server's from byte 4 on; the storage is not a copy of the current source.

The other two changes the test exercises are handled correctly: a source whose early binlogs were `PURGE`d before any fetch is backed up from the first binlog that remains, and a source restarted while `pull` streams is reconnected to and caught up to an exact copy.

### Impact

- The identity case is a silent, wrong backup: after a failover the operator believes the binlogs are being captured, while the first binlog of the new source is missing and the storage holds a different server's data. Backups are safety-critical, so a silent `exit 0` here is the worst outcome.
- The reset case wedges the storage: every subsequent `fetch` exits 1 with a message about an offset, never saying that the source's history was reset, so the cause is hard to find.
- Both are routine operations (a GTID reset, a promotion), not misuse.

### Expected behaviour

The storage records the source's identity and lineage, and `fetch` refuses to continue against a source that does not match it, with a clear message ("this storage was written from server &lt;uuid&gt; / binlog generation &lt;n&gt;; the source is &lt;uuid&gt; / &lt;n&gt;"), so the operator starts a new storage deliberately rather than getting a wedged or silently wrong one.

### Suggested fix

- Record the source `server_uuid` (and, where available, a binlog lineage marker) in the storage metadata when a storage is first written, and verify it on every open; a mismatch is a clear, fatal error, not a resume.
- Detect a restarted binlog sequence (the source's current `binlog.000001` being shorter than, or different from, the stored one) and report it rather than looping on an out-of-range offset.

**Update (2026-11-17):** no in-place repair exists (`extra/qa/stuck_storage_recovery_test.py`). When the new source's history is shorter than the stored one, `fetch` is stuck and deleting or emptying the last binlog only removes transactions that exist nowhere else. When it is longer, `fetch` exits 0 and continues into the new source's binlog of the same name or GTID range: the storage then holds four binlogs of the old source and one of the new, 13 transactions the new source still has are missing, a replica of `pull` ends with other data than the source and no error, and `search_by_gtid_set` answers success for transactions that are not stored. Deleting, emptying or purging the last binlog changes nothing. Only a fresh storage next to the old one is correct.

### Tests

- `extra/qa/source_change_test.py` runs the reset, identity, purge and restart scenarios and checks, after each, that the storage is still a valid copy of the current source. The reset and identity scenarios fail today on MySQL 8.4.8; purge and restart pass.
- `extra/qa/pull_reconnect_test.py` makes each change twice: during a reconnect inside one running `pull`, and across a stop and a fresh start. On 2026-12-18 (debug build, MySQL 8.4.8, both modes) the identity change went unnoticed in both variants: `pull` kept running with no error and stored the second server's binlogs next to the first's. A reset or purge stops `pull` with the source's ER 1236 in both variants, so the reconnect path is no worse than a restart here.

@verified Verified on Linux (Ubuntu 24.04, GCC 14, AddressSanitizer build) with MySQL 8.4.8 and file storage. Open on upstream main @ `ee82afa`. Since `0442214`: `extra/qa/stuck_storage_recovery_test.py` (Mondays position, Fridays gtid), states `source_reset` and `source_reset_longer`; the repairs that stay wrong are known failures of this ticket.
