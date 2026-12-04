---
number: 71
anchor: casevariant
title: On a case-insensitive file system, a case variant of a stored binlog's name from the source truncates that binlog
type: Bug
component_line: security · binsrv (storage_core, filesystem_storage_backend)
jira: PBS-157
jira_overview: PBS-157
status: open
status_text: Open
priority: Low
component: binsrv (storage_core, filesystem_storage_backend)
related: PBS-131
reached: A compromised source or an attacker on an unverified connection (PBS-134); filesystem storage on a case-insensitive mount (macOS default, SMB, vfat, ext4 casefold)
---
### Summary

`storage_core::open_binlog()` decides whether a binlog exists by comparing its name byte for byte with the names in `binlog.index` (`storage_core.cpp:287-289`). A name the list does not hold is opened in create mode, which the filesystem backend maps to `std::ios_base::trunc` (`filesystem_storage_backend.cpp:201-205`). On a file system that ignores case, `BINLOG.000001` is "new" to the list but is the existing file `binlog.000001` on disk, so that file is truncated, and its metadata is replaced when the new binlog's metadata is saved.

### Reproduction

1. Put the filesystem storage on a vfat file system (a loop mount; `probe` and `PROBE` are the same file there) and run `fetch`: `binlog.000001` is stored.
2. The source runs `FLUSH BINARY LOGS` and a workload; the renaming proxy of `extra/qa/hostile_source_test.py` renames the next binlog to `BINLOG.000001`.
3. `fetch` through the proxy exits 0. The file `binlog.000001` now holds the next binlog's events (1,035 bytes); its earlier content is gone, and `binlog.000001.json` describes the new content. `binlog.index` lists `./binlog.000001` and `./BINLOG.000001`.
4. The next `fetch` exits 1 with `binlog index contains a reference to a non-existing object`; `list` exits 0 and shows one binlog.

### Impact

- A hostile source that rotates to `BINLOG.000001` replaces the oldest stored binlog and its metadata with its own content; the index then lists both names, and `fetch` exits 0.
- The default Linux setup is not affected, and neither is S3 storage, whose keys are case-sensitive.

### Expected behaviour

Creating a binlog never replaces an existing file.

### Suggested fix

- Open new binlog files exclusively (`O_CREAT | O_EXCL`, or `std::ios::noreplace`) and fail when the file exists.
- PBS-131's fix, accepting only safe base names from the source and optionally only the storage's own base name, closes this as well.

### Tests

`extra/qa/hostile_source_test.py`, case `case_variant` (added in `7746110`), listed in `extra/qa/nightly/qa_known_failures.txt`. It runs only with `--case-insensitive-dir`, a directory on a file system that ignores case where the storage is then placed; the nightly has no such mount and does not run it.

@verified Verified on Linux (Ubuntu 24.04, GCC 14, the nightly's debug build of 2026-11-15; `pbt-init` @ `384d200` changes no product code after it, upstream main @ `2b18690`) with MySQL 8.4.8 in position mode and the storage on a vfat loop mount, 2026-11-16. macOS, SMB and ext4 casefold were not tested; Unicode normalisation on macOS should behave the same way, not checked.
