---
number: 56
anchor: filemodes
title: Storage files take their mode from the umask: binlogs are world-readable under umask 022 and world-writable under umask 000
type: Bug
component_line: security · binsrv (filesystem_storage_backend), util (file helpers)
jira: PBS-129
jira_overview: PBS-129
status: open
status_text: Open
priority: Medium
component: binsrv (filesystem_storage_backend), util (file helpers)
reached: The filesystem storage backend under the usual umask 022 or a permissive one (every mode)
field_order: Status|Priority|Component|Jira
field.Jira: PBS-129
---
### Summary

The filesystem backend creates binlog data with `std::ofstream` and metadata, the index and `metadata.json` with a write-then-rename helper, and never sets a mode, so the files get `0666 & ~umask`. `filesystem_storage_backend.cpp` has a `// TODO: check permissions here`. MySQL creates its own binlogs 0640 whatever the umask. Only the telemetry reports set an explicit mode.

### Reproduction

1. Run `extra/qa/file_security_test.py`. It runs `fetch` under umask 022 and 000 and records the mode of everything created.
2. Umask 022: binlog data, binlog metadata, `binlog.index`, `metadata.json` and the log are 0644 (world-readable).
3. Umask 000: all of them are 0666 (world-writable). The storage directory is 0775.

### Impact

- Binlogs hold every change made on the source, including personal data and sometimes credentials in statements. On a shared host, any local user can read an unencrypted storage.
- Under a permissive umask (some service managers and containers), any local user can rewrite binlogs and metadata, which PBS then serves to replicas (see also PBS-126).

### Expected behaviour

Storage files are created 0640 (or 0600) and directories 0750, as MySQL does, independently of the umask.

### Suggested fix

- Create files with `open(2)` and an explicit mode, or call `std::filesystem::permissions` right after creating them.
- Optionally warn at startup when the storage directory is group- or world-writable.

### Tests

`extra/qa/file_security_test.py` cases `modes/022` and `modes/000`.

@verified Verified on Linux (Ubuntu 24.04, GCC 14, debug build) on `pbt-init` @ `23ef45c` (upstream main @ `2b18690`), 2026-11-16.
