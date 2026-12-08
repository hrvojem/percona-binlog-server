---
number: 62
anchor: metadatastripplaintext
title: Removing the encryption record from the last binlog's metadata makes PBS append plaintext to an encrypted storage
type: Bug
component_line: security · binsrv (storage_core)
jira: PBS-136
jira_overview: PBS-136
status: open
status_text: Open
priority: High
component: binsrv (storage_core)
related: PBS-126, PBS-127
reached: An encrypted storage that someone can write to without holding the keyring; the next `fetch` / `pull` that resumes its last binlog
---
### Summary

The encryption record of a binlog (wrapped file key, IV, cipher, KEK id) lives in its metadata file, `binlog.NNNNNN.json`, which nothing authenticates (PBS-126). `storage_core::validate_binlog_encryption_record()` (`storage_core.cpp:1184-1201`) checks a record only when it is present. A missing record is accepted even when the configuration has an `encryption` section and `metadata.json` says `generic`. When `fetch` or `pull` resumes, it reopens the last binlog for append and passes that binlog's loaded record to `write_data_to_stream()`, which writes plaintext when there is none (`storage_core.cpp:1436-1444`). The metadata is then saved again without a record, so the binlog stays plaintext until the next rotation.

PBS-127 needs a changed configuration, and the PBS-126 property `StorageNeverServesABinlogStrippedOfEncryption` covers the read side (forged plaintext is served). This is the write side: someone who can only write to the storage turns off encryption for data PBS has not received yet.

### Reproduction

1. `fetch` into an encrypted storage (KEK `alpha`, AES-256-CTR) from a source with 20 rows carrying a marker string. The stored `binlog.000001` does not contain the marker, and its metadata has an `encryption` member.
2. Delete the `encryption` member from `binlog.000001.json`. The configuration and the keyring stay as they are.
3. Insert 20 rows with a second marker on the source and run `fetch` again: it exits 0.
4. The 2,026 bytes appended to `binlog.000001` contain the second marker in clear. The log has no warning or error; it still prints `storage encryption format: generic`.

### Impact

- An attacker with write access to the bucket or the shared directory, and no key, edits one JSON file while PBS is stopped (between periodic `fetch` runs, or before a `pull` restart). Everything PBS receives until the next rotation, up to a whole binlog, is then stored where the attacker can read it.
- Nothing reports it: the run succeeds, and `metadata.json` still says the storage is encrypted.

### Expected behaviour

With encryption configured, or recorded in `metadata.json`, a binlog whose metadata has no encryption record is refused: the storage does not open for writing, and nothing is appended in plaintext.

### Suggested fix

- In `load_and_validate_binlog_metadata_set()` and again in `open_binlog()`, treat "the storage is encrypted, this binlog has no encryption record" as an error. If a storage may legitimately hold older plaintext binlogs (encryption added later), allow that only for binlogs before the first encrypted one, never for the binlog being appended to.
- Longer term, authenticate the per-binlog metadata with a MAC keyed from the KEK, covering the name, size, GTIDs and the whole encryption record (PBS-126).

### Update (2026-11-16): `null` does the same

Setting the member to `null` (`"encryption": null`) is taken as no record too: `fetch` exits 0, appends in plaintext (20 marker rows readable, the first at offset 3,308 of 5,420) and saves the metadata without a record. An empty object, a record without its data envelope and a `kek_id` the keyring lacks are refused.

**Update (2026-11-16, third pass):** the read side, end to end. The data file of an encrypted binlog was replaced with plaintext events (the source's own binlog with the value of one WRITE_ROWS event changed and its CRC32 recomputed) and the `encryption` member deleted from its metadata; `metadata.json` still says the storage is encrypted and `pull` runs with the keyring. `pull` serves the file and a MySQL 8.4.8 replica applies the attacker's row, in position mode and with `SOURCE_AUTO_POSITION=1`, with no error on either side. Unlike the bit flips of PBS-126, the attacker writes whole events with valid checksums. The write side behaves the same in rewrite mode (6 new rows in plaintext in `rw.000004`).

### Update (2026-12-08): position mode only

Since PBS-165 a start in GTID mode opens a new binlog instead of appending to the last one, and that new binlog is encrypted as `metadata.json` says. `metadata_tamper_test gtid/strip_encryption` passes on `7ca9067`. Position mode is unchanged. The other side of the same change is [[109]].

### Tests

`extra/qa/metadata_tamper_test.py`, case `strip_encryption` (added in `7746110`; Tuesdays in the nightly, position mode), listed in `extra/qa/nightly/qa_known_failures.txt`. It fails the same way in GTID mode. A `fetch` that refuses the edited metadata passes it. Not added: a property next to `StorageNeverServesABinlogStrippedOfEncryption` in `tests/storage_property_test.cpp`. Since `732410b` the test also has `encryption_null` (a known failure of this ticket) and the cases of the refused forms, which pass. Since `eb0194d`: `extra/qa/replica_tamper_test.py`, case `plaintext_swap` (position on Thursdays, gtid on Sundays), and `rewrite_attack_test.py`, case `storage_tail_encryption_removed`; known failures of this ticket.

@verified Verified on Linux (Ubuntu 24.04, GCC 14, the nightly's debug build of 2026-11-15; `pbt-init` @ `384d200` changes no product code after it, upstream main @ `2b18690`) with MySQL 8.4.8 in position mode, 2026-11-16.
