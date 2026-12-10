---
number: 61
anchor: hugegtidset
title: One logged-in replica stalls the replication source for every replica with a large GTID set
type: Bug
component_line: security · minimysql (network_service), operations (sender_context)
jira: PBS-135
jira_overview: PBS-135
status: open
status_text: Open
priority: Low
related: PBS-169 (a GTID set that already covers every stored transaction stalls the listener the same way)
component: minimysql (network_service), operations (sender_context)
reached: A `pull` listener in GTID mode and any client with the replica credentials
---
### Summary

The listener serves all sessions on one `io_context`. A COM_BINLOG_DUMP_GTID carrying a GTID set of 1,000,000 intervals (a 16 MB packet, within the protocol limit) keeps it busy for about 12 seconds: parsing the set, the purged-GTID check of PBS-120 and the auto-positioning all run on that thread. During that time no other client is served, including replicas that are already streaming and new connections. The requests are handled one after another, so a replica that repeats them keeps the source stalled indefinitely. About 100 MB of resident memory stays allocated afterwards.

### Reproduction

1. Run `extra/qa/listener_replica_dos_test.py` (case `huge_gtid_set`): `pull` in GTID mode with about 28 MB stored, one logged-in client sending the 1,000,000-interval set, and an ordinary `mysqlbinlog` dump started 0.5 s later.
2. The hostile request is answered after 12.6 s. The ordinary client is served after 12.3 s, compared with 0.1 to 0.2 s otherwise. Resident memory goes from 23 to 122 MB and stays there.
3. `huge_gtid_sets_parallel` (8 such clients at once): their replies come at 13, 26 and 39 s, and so on.
4. Other replica-side pressure is handled well: 300 open blocking dumps and 20 dumps that never read leave the ordinary client served in about 0.2 s.

### Impact

- One compromised or misbehaving replica (or anyone holding the replica credentials; see PBS-134) can stall replication for every replica of the binlog server and push their lag up at will.

### Suggested fix

- Limit the size of the GTID set a dump may send (number of UUIDs and intervals), well below what the frame size allows.
- Do the CPU-heavy GTID work off the I/O thread (a worker pool), or make the GTID set operations linear in the number of intervals.
- Release the memory of the parsed set once the dump has been positioned.

### Tests

`extra/qa/listener_replica_dos_test.py` case `huge_gtid_set`, listed in `qa_known_failures.txt`. Its cases `many_dumps` and `stalled_readers` pass.

@verified Verified on Linux (Ubuntu 24.04, GCC 14, debug build) on `pbt-init` @ `384d200` (upstream main @ `2b18690`) with MySQL 8.4.8, 2026-11-16.
