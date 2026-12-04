---
number: 91
anchor: indexrewrite
title: `binlog.index` is rewritten in full at every rotation, so the bytes written per rotation grow with the number of binlogs
type: Bug
component_line: performance · binsrv (storage_core)
status: open
status_text: Open
priority: Low
component: binsrv (storage_core)
related: PBS-82, PBS-164
reached: Storages with many binlogs: small `rewrite.file_size`, a source that rotates often, or PBS-164
---
### Summary

Every rotation saves the whole index again (`storage_core.cpp:1083-1093`, called at `:417`). The bytes written per rotation grow by about 16 per existing binlog: 2.7 KB for the first rotations, 15.7 KB at 1,000 binlogs. For a storage of 0.33 MiB in 1,000 binlogs, 8.7 MiB were written; 18.8 MiB at 1,500. Extrapolated, about 3 GiB of writes at 20,000 binlogs and 75 GiB at 100,000 (not run). On S3 the index is uploaded in full each time.

### Measurements that are fine

5,000 rotations took 55 to 130 ms each with no clear growth, `list` needs 0.1 s at 300 binlogs and 3 s at 5,000, and memory stays at about 32 MiB. A binlog sequence number above 999,999 is refused cleanly.

### Suggested fix

Append to the index (one line per new binlog, synced) and rewrite it only on a purge or a repair.

### Tests

Since `0442214`: `extra/qa/resource_exhaustion_test.py`, case `rotation_flood`, a known failure of this ticket.

@verified Verified on Linux (Ubuntu 24.04, GCC 14, debug builds: the nightly's of 2026-11-15 and the merge of upstream `4717df9`; harnesses of `pbt-init` @ `0442214`) with MySQL 8.4.8, 2026-11-17. File storage; the bytes written are exact, the timings are from a shared host.
