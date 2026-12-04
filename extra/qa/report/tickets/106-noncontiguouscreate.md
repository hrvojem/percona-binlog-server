---
number: 106
anchor: noncontiguouscreate
title: A crash while creating a binlog whose sequence number is not the next one leaves a storage that cannot be opened
type: Bug
component_line: binsrv (storage_core)
status: open
status_text: Open
priority: Low
component: binsrv (storage_core startup recovery)
related: PBS-81, PBS-141, PBS-158
reached: `fetch` / `pull` in position mode killed at a rotation where the source's binlog number jumps
---
### Summary

The fix for PBS-81 (PBS-59) recovers an interrupted binlog creation only when the leftover binlog is `name.next()` of the last binlog in `binlog.index` (`collect_interrupted_rotation_objects()`, `src/binsrv/storage_core.cpp`). Its comment already notes one gap: a rotation with a base-name change is not covered. A rotation to a higher sequence number that is not the next one is not covered either. This happens in position mode when the source's next binlog is, for example, `binlog.000004` after `binlog.000002`.

A crash after the new data file is created, but before `binlog.index` lists it, leaves a file that holds at most the binlog magic. Its metadata file, if present, records size 4. Startup does not treat it as a leftover, and every later start fails with "storage contains an object that is not referenced in the binlog index".

### Steps to reproduce

1. Take a position-mode storage whose `binlog.index` lists `binlog.000001` and `binlog.000002`.
2. Add an empty `binlog.000004`, or one holding the 4-byte magic, with or without a `binlog.000004.json` of size 4. This is the state a kill leaves between the creation steps.
3. Run `fetch` or `pull`. It exits with 1: `std::exception caught: storage contains an object that is not referenced in the binlog index`. Nothing is removed.

### Analysis

A TLA+ model of the storage write order and recovery (`extra/qa/tla/PbsStorage.tla`) covers the file and S3 backends, with kills and power loss at every step. For a source whose binlog numbers are consecutive, every reachable state recovers; the largest run checked about 20,000 distinct states. With a gap in the numbers, the model finds this case right away.

`extra/qa/tla/conform.py` rebuilt each of the 128 storage shapes the model reaches as a real storage and ran the real recovery on it. All 128 match the model, including the 6 shapes of this ticket, which the binary refuses as above.

### Impact

Narrow. The crash window is the few milliseconds of a rotation, and a jump in the source's binlog numbers mostly comes with a source change (PBS-141) or a binlog index edited on the source. Rewrite (GTID) mode names its binlogs itself and is not affected. When it happens, the storage needs manual repair before `fetch` or `pull` can run again.

### Expected behaviour

Treat as a leftover of an interrupted rotation any binlog that has the same base name, a higher sequence number than the last indexed binlog, no index entry, at most the binlog magic in its data file, and metadata (if any) of size 4. Handle a base-name change the same way.

### Tests

Property test `StorageCrashWhileCreatingNonConsecutiveBinlogIsRecovered` (`tests/storage_property_test.cpp`), from the second property suite, where it is PBT-062. Also the model `extra/qa/tla/MC_fs_gap`, and the conformance run with `extra/qa/tla/shapes.py` and `conform.py`.

@verified Reproduced on 2026-12-04 with a debug build of `pbt-init` at `7532ed4`, filesystem storage.
