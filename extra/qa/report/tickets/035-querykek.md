---
number: 35
anchor: querykek
title: `list` and `search_by_*` report an empty storage when the keyring no longer holds the storage's KEK
type: Bug
component_line: regression · binsrv/storage (querying_only, encryption)
jira: PBS-108
jira_overview: PBS-108
status: fixed
status_text: Fixed upstream
article_status: Fixed upstream in `74e2f8f` (PBS-108, #229)
priority: Medium
component: binsrv/storage (storage_core::load_and_validate_binlog_metadata_set)
reached: `list` / `search_by_*` on an encrypted storage with a keyring that does not hold its KEK (wrong keyring file, KEK removed during a key rotation)
field_order: Status|Priority|Component|Introduced in|Jira
field.Introduced in: `9989a4a` (PBS-59)
field.Jira: PBS-108
---
### Summary

`9989a4a` (PBS-59) moved the call of `validate_binlog_metadata()` into the `try` block of `storage_core::load_and_validate_binlog_metadata_set()`. In `querying_only` mode that block skips any binlog whose metadata throws. `validate_binlog_metadata()` also checks that the keyring is initialized and holds the KEK named in the binlog's encryption record. So when the keyring does not hold the KEK, every encrypted binlog is skipped and `list` answers `{"version":1,"status":"success","result":[]}`. Before the change it answered `{"status":"error","message":"found encryption record in the binlog metadata but keyring does not contain the specified KEK ID"}` with exit code 1.

The same happens without any keyring: with neither a `keyring` nor an `encryption` section in the configuration, `validate_binlog_metadata()` raises `found encryption record in the binlog metadata but keyring is not initialized` inside the same block, and every encrypted binlog is skipped too. When the `encryption` section names a KEK that the keyring lacks, opening still fails, in the storage constructor.

The commit makes query modes ignore inconsistencies on purpose, so that a damaged storage can still be inspected. A keyring that does not match the storage is a configuration error, though, not damage to the storage, and it now looks like a storage that holds no binlogs.

### Reproduction

1. Fetch into an encrypted storage (two binlogs).
2. Replace the keyring with one that does not hold the KEK, and remove the `encryption` section from the configuration.
3. `binlog_server fetch config.json` fails with `keyring does not contain the specified KEK ID` (correct).
4. `binlog_server list config.json` exits with 0 and prints `{"version":1,"status":"success","result":[]}`, while the storage still holds `binlog.000001`, `binlog.000002`, their metadata, `binlog.index` and `metadata.json`.

In the same state, `search_by_timestamp` (for a time before and one after the stored data) and `search_by_gtid_set` exit with 1 and print `{"version":1,"status":"error","message":"Binlog storage is empty"}`: an error, but one that says the backup holds nothing and does not mention the keyring.

### Impact

- With a wrong keyring file, or after a KEK was removed during a key rotation, the inspection commands report an empty backup with status `success`. A script that checks the status sees a storage without binlogs, not a configuration error.
- A point-in-time recovery that starts by searching the storage is told the storage is empty, and gets no hint that the keyring is the problem.

### Expected behaviour

Configuration errors (keyring not initialized, KEK not in the keyring) are reported as errors in every mode, as before. Only damaged or inconsistent storage objects are skipped in `querying_only` mode.

### Suggested fix

Keep the keyring and KEK checks out of the skipping `try` block (for instance, run them for every loaded record after the block, or once before loading), so that they raise in `querying_only` mode too. Alternatively, report the skipped binlogs and the reason in the JSON response.

### Resolution

Fixed upstream in `74e2f8f` ("PBS-108 bug: Report keyring errors in list and search_by_* commands", #229), as suggested above: the keyring and KEK checks moved out of `validate_binlog_metadata()` into a new `validate_binlog_encryption_record()`, which runs for every loaded binlog after the skipping `try` block, so they fail in every mode. Inconsistent GTID sets in the metadata are still skipped in `querying_only` mode. Upstream extended the MTR test `binlog_streaming.encryption`: with a keyring that lacks the storage's KEKs, `list`, `search_by_timestamp` and `search_by_gtid_set` must fail with the missing-KEK error.

Verified on `pbt-init` @ `2f35994` (the merge of `74e2f8f`, debug build): `StorageQueryingReportsKeyringErrors` passes 2,000 cases, all three variants included, and `binlog_streaming.encryption_keyring_removed` and `binlog_streaming.encryption` pass on MySQL 8.0.45, 8.4.8 and 9.7.2. Both were removed from the nightly's known failures (`d5784f3`).

### Tests

- MTR: `binlog_streaming.encryption_keyring_removed` case 1 expects `list` to fail with the KEK error. It passed before `9989a4a` and fails since on MySQL 8.0.45, 8.4.8 and 9.7.2 (`At line 70: Command "exec" succeeded, should have failed with error '1'`). Case 1 now also requires `search_by_timestamp` and `search_by_gtid_set` to fail with the KEK error.
- `tests/storage_property_test.cpp`: `StorageQueryingReportsKeyringErrors` opens a generated encrypted storage for queries with a keyring without its KEK (the `encryption` section naming another KEK the keyring holds, or naming the missing one), or with no keyring and no `encryption` section, and requires an error naming the keyring, the KEK or the encryption. It fails in every run: `a keyring without 'gamma32' and an encryption section naming 'gamma16' succeeded with 0 binlog(s) instead of failing`, and likewise with no keyring. The variant whose `encryption` section names the missing KEK passes.

@verified Verified on Linux (Ubuntu 24.04, GCC 14, debug build) on `pbt-init` @ `f141f14` (upstream main @ `9989a4a`): the MTR test fails on all three MySQL versions, and a copy of it that prints the command outputs (MySQL 8.4.8) shows the `fetch` error, the empty `list` result and the search errors above (MySQL 9.7.2).
