---
number: 54
anchor: plaintextdowngrade
title: An encrypted storage started without an `encryption` section silently writes new binlogs in plaintext
type: Bug
component_line: security · binsrv (storage_core)
jira: PBS-127
jira_overview: PBS-127
status: closed
status_text: Closed: not a bug
priority: High
component: binsrv (storage_core)
reached: An encrypted storage started with a configuration that keeps the keyring but has no `encryption` section (every mode)
---
### Summary

When the storage is opened with a configuration that has a `keyring` but no `storage.encryption` section, PBS opens an encrypted storage without complaint and writes every new binlog in plaintext. `generate_binlog_encryption_record()` returns nothing when no KEK is active, and `validate_metadata()` compares the configured encryption format with the one in `metadata.json` only when both are set, so "none configured" passes. `metadata.json` keeps saying `"encryption": "generic"` while the new binlogs are plaintext. Nothing is logged.

### Reproduction

1. Run `storage_property_test --run_test=StorageStartedWithoutEncryptionKeepsEncrypting`. It writes an encrypted binlog, removes only the `encryption` section from the configuration (keeping the keyring, which the existing binlogs need to be read), opens the storage again and writes the next binlog.
2. Result: "started without an 'encryption' section but with the keyring, the storage of an encrypted binlog wrote the next binlog in plaintext without an error". The minimal case is any KEK and cipher with a single 1-byte event.
3. With the keyring removed as well, the start is refused ("found encryption record in the binlog metadata but keyring is not initialized"), which is correct.

### Impact

- A deployment mistake, such as a configuration template or a config-management change that drops the section, removes encryption at rest from every binlog written from then on, without any sign. Operators who rely on `metadata.json` or on having configured encryption once would believe the data is encrypted.
- Someone who can edit the configuration but cannot read the keyring can turn encryption off for future data.

### Expected behaviour

A storage whose metadata records an encryption format refuses to start without an `encryption` section, or at least keeps encrypting with the last KEK and logs a warning. Turning encryption off should be an explicit, logged decision.

### Suggested fix

- In `validate_metadata()`, treat "format in metadata, none in the configuration" as an error, like the mismatched-format case.
- If disabling encryption is a supported operation, require an explicit setting and record in `metadata.json` from which binlog on the storage is unencrypted.

### Tests

`StorageStartedWithoutEncryptionKeepsEncrypting` in `tests/storage_property_test.cpp` (a known failure in `extra/qa/nightly/known_failures.txt`).

**Update (2026-12-04, Jira):** PBS-127 was closed as Not a Bug: removing the `storage.encryption` section is the way to turn encryption off for the binlogs that follow. A documentation ticket was requested for it (PBS-170, a later report of the same behaviour, was closed as its duplicate).

@verified Verified on Linux (Ubuntu 24.04, GCC 14, debug build) on `pbt-init` @ `23ef45c` (upstream main @ `2b18690`), 2026-11-16.
