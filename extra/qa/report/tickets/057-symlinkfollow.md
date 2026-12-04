---
number: 57
anchor: symlinkfollow
title: The filesystem storage writes through symlinks planted in the storage directory
type: Bug
component_line: security · binsrv (filesystem_storage_backend), util (file helpers)
jira: PBS-130
jira_overview: PBS-130
status: open
status_text: Open
priority: Medium
component: binsrv (filesystem_storage_backend), util (file helpers)
reached: A storage directory that an account other than PBS's can write to (group-writable, shared mounts), filesystem backend
---
### Summary

The backend opens the next binlog with `std::ofstream` and writes metadata through `<name>.tmp` followed by a rename. Both follow symlinks, and the names are predictable (the next binlog's sequence number, `binlog.index.tmp`, `binlog.NNNNNN.json.tmp`). The startup listing accepts a symlink to a regular file, since `directory_entry::is_regular_file()` follows links. A symlink planted under one of those names makes PBS write into the file it points to.

### Reproduction

1. Run `extra/qa/file_security_test.py` case `symlinks`. While `pull` runs, it plants three symlinks in the storage directory, each pointing at a file outside it: the next binlog (`binlog.000002`), `binlog.000002.json.tmp` and `binlog.index.tmp`. The source then runs `FLUSH BINARY LOGS` and writes.
2. All three target files are overwritten: with the binlog magic, the binlog metadata and the index.
3. The rename then moves the symlinks into place: `binlog.index` and `binlog.000002.json` are themselves symlinks afterwards, so every later write goes outside the storage too.

### Impact

- An account that can write the storage directory but not PBS's other files (a group-writable directory, a shared NFS mount, a backup operator) can make PBS overwrite any file its account can write, such as its configuration, the keyring or another service's data. If PBS runs as root, that means any file.
- It can also redirect binlog data and the index to a place it controls.

### Expected behaviour

PBS never writes through a symlink in the storage directory. A symlink found there is refused at startup or replaced, not followed.

### Suggested fix

- Create files with `open(2)` using `O_CREAT | O_EXCL | O_NOFOLLOW` (temporary files) or `O_NOFOLLOW` (appends), or `openat()` on a directory descriptor.
- Remove an existing `.tmp` before creating it, and treat any symlink in the storage directory as an error in `do_list_objects()` (use `symlink_status`).

### Tests

`extra/qa/file_security_test.py` case `symlinks`.

@verified Verified on Linux (Ubuntu 24.04, GCC 14, debug build) on `pbt-init` @ `23ef45c` (upstream main @ `2b18690`), 2026-11-16.
