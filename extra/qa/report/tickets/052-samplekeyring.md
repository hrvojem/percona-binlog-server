---
number: 52
anchor: samplekeyring
title: The sample `keyring_data.json` is rejected: record `beta` holds 31 bytes for AES-256-GCM
type: Bug
component_line: sample files (keyring_data.json)
jira: PBS-160
jira_overview: PBS-160
status: fixed
status_text: Fixed upstream (PBS-160)
article_status: Fixed upstream in `488d41c` (PBS-160, #246), merged into `pbt-init` as `626c7ad`
priority: Low
component: keyring_data.json (repository root), binsrv (keyring_record)
reached: A `keyring` section pointing at the repository's sample keyring (every mode, every version since PBS-39)
field_order: Status|Priority|Component|Introduced in
field.Introduced in: `3fa03b3` (PBS-39 part 1)
---
### Summary

The sample keyring next to `main_config.json` in the repository root cannot be used. Its record `beta` declares `AES-256-GCM`, which needs a 32-byte key, but its `data_hex` has 62 hex digits (31 bytes). `keyring_record::validate()` rejects it, and because the whole file is validated, the keyring cannot be loaded at all: every operation with a `keyring` section pointing at the sample stops with `key data length mismatch in keyring record 'beta'`, even when the storage uses only `alpha`.

### Reproduction

1. Point `keyring.uri` at the repository's `keyring_data.json` and add `"encryption": {"format": "generic", "kek_id": "alpha", "cipher": "AES-256-CTR"}` to the storage.
2. Run `binlog_server fetch <config>` or `pull`: exit 1 with `std::exception caught: key data length mismatch in keyring record 'beta'`. The same with `pbs-0.4.1`.
3. With record `beta` removed, or with a 64-digit key, the same configuration works.

### Impact

- Anyone who starts from the shipped sample to try encryption gets a failure that looks like a problem with their own setup.
- One malformed record makes the whole keyring unusable, including the KEK the storage actually uses. With a real keyring, adding a bad record (for example during a key rotation) stops every instance that reads that file.
- The message names the record but not the expected and actual sizes.

### Expected behaviour

The sample keyring loads. A record with a key of the wrong size is reported with both sizes; whether one bad record should make the other records unusable is a decision worth documenting.

### Suggested fix

- Give `beta` a 64-digit key in `keyring_data.json`.
- Report the sizes: `key data length mismatch in keyring record 'beta': 31 bytes, AES-256-GCM needs 32`.
- Optionally validate only the record named by `storage.encryption.kek_id` strictly and warn about the others.

### Tests

`extra/qa/upgrade_test.py` and `extra/qa/pull_variety_test.py` write a keyring with only `alpha` for their encrypted cases because of this.

**Update (2026-12-08): fixed upstream** by `488d41c` (PBS-160, #246), merged into `pbt-init` as `626c7ad`. The `beta` record in `keyring_data.json` and in the README sample now has a 32-byte key. The validation error now names both sizes ("31 bytes, AES-256-GCM needs 32"). A keyring with one invalid record is still rejected as a whole, which is now documented. Re-checked on the merged debug build: `config_contract_test` `sample/readme_config`, `sample/readme_keyring`, `sample/repo_main_config` and `sample/readme_config_good_keyring` pass, and their known-failure entries were removed.

@verified Verified on Linux (Ubuntu 24.04, GCC 14) with the current debug build (`pbt-init` @ `c0d57f9`, upstream main @ `2d7dc80`) and with `pbs-0.4.1`.
