---
number: 86
anchor: encryptiononplaintext
title: After encryption is turned on for a plain storage, `fetch` keeps appending plaintext to the open binlog
type: Bug
component_line: security · binsrv (storage_core)
jira: PBS-162
jira_overview: PBS-162
status: open
status_text: Open
priority: Medium
component: binsrv (storage_core)
related: PBS-100, PBS-127, PBS-136
reached: Adding `keyring` and `storage.encryption` to the configuration of a storage that was written without encryption
---
### Summary

When the configuration gains an `encryption` section, the storage records the format in `metadata.json` (`storage_core.cpp:174-178`), but the binlog that is open for append keeps writing with its own, empty encryption record (`:329`, `:1010`). Everything received until the next rotation is stored in clear, while `metadata.json` says `"encryption":"generic"` and the README says that all binlog data files will be encrypted.

### Reproduction

1. A plain storage with two binlogs. Add `keyring` and `storage.encryption` to the configuration.
2. `list`: exit 0; `metadata.json` now records `generic` (the write by a query command is PBS-100).
3. Insert 12 rows on the source and run `fetch`: exit 0, no warning. The 1,370 bytes appended to the open binlog are plaintext; all 12 rows are readable in the file.
4. After the next rotation the new binlog is encrypted, and `pull` serves all three correctly.

### Impact

Data received after the operator enabled encryption sits in clear in a storage that advertises itself as encrypted, up to a whole binlog (the source's `max_binlog_size`, or `rewrite.file_size` in GTID mode), with no sign anywhere.

### Expected behaviour

Once encryption is configured, nothing more is appended in plaintext: the open binlog is closed and a new, encrypted one started, or the start is refused with an instruction.

### Suggested fix

When the storage's encryption format changes from none to a format, rotate at start-up (in rewrite mode PBS names its own binlogs, so this is cheap); in position mode log a warning that names the binlog that stays plaintext, or refuse to append to it.

**Update (2026-12-08): position mode only.** Since PBS-165 a start in GTID mode opens a new binlog, which is encrypted from its first byte. `keyring_test gtid/b_encryption_on` passes on `7ca9067`.

### Tests

Since `0442214`: `extra/qa/keyring_test.py`, case `b_encryption_on`, a known failure of this ticket.

@verified Verified on Linux (Ubuntu 24.04, GCC 14, debug builds: the nightly's of 2026-11-15 and the merge of upstream `4717df9`; harnesses of `pbt-init` @ `0442214`) with MySQL 8.4.8, 2026-11-17. File storage; 1,414 bytes of plaintext in position mode and 6,780 in GTID mode in these runs.
