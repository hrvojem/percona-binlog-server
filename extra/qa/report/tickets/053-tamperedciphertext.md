---
number: 53
anchor: tamperedciphertext
title: Encrypted binlog data can be changed undetected: AES-CTR has no MAC and the sender does not verify CRC32
type: Bug
component_line: security · binsrv (storage encryption), operations (sender)
jira: PBS-126
jira_overview: PBS-126
status: open
status_text: Open
priority: Medium
component: binsrv (storage_core, encryption_config), operations (sender_single_file_context), binsrv (indexed_event_block)
related: PBS-104 (CTR keystream reuse)
reached: An encrypted storage that someone can write to without holding the keyring (a shared file system, an S3 bucket, a backup copy), every mode
field_order: Status|Priority|Component|Jira|Related
field.Jira: PBS-126
---
### Summary

Storage encryption protects the confidentiality of binlog data but not its integrity. The data is encrypted with AES-CTR only (`encryption_config.cpp` accepts only CTR mode), and nothing authenticates it: the file key envelope carries a GCM tag, the data has none, and the binlog metadata records only sizes. AES-CTR encrypts by XOR with a keystream, so XORing a ciphertext byte XORs the same plaintext byte. CRC32 is affine in its input (`crc(m ^ d) = crc(m) ^ crc(d) ^ crc(0)` for equal lengths), so the event's CRC32 footer can be patched to match without knowing the plaintext. Someone who can write the storage but holds no key can therefore change chosen bytes of a stored event and keep its checksum valid, knowing only where the event lies in the file.

PBS itself does not even catch a change that leaves the CRC32 wrong. In position mode the sender indexes events by size only (`indexed_event_block.cpp:223`, "TODO: consider performing checksum validation here"); only the FORMAT_DESCRIPTION's checksum is verified. A changed event is streamed as it is, and only a replica that verifies checksums notices.

### Reproduction

1. Run `storage_property_test --run_test=StorageDetectsTamperingWithEncryptedBinlogData`. It writes an encrypted binlog (any KEK of the test keyring, AES-128/192/256-CTR) holding a FORMAT_DESCRIPTION with CRC32, a PREVIOUS_GTIDS_LOG and events with valid CRC32 footers. It checks that the untouched binlog reads back exactly and is stored encrypted, then XORs bytes into one event's payload in the ciphertext file, optionally patching the CRC32 footer, and reads the binlog back through `sender_context` as `pull` serves a replica.
2. Minimal case (Hegel shrinks to it): AES-128-CTR, one event with a 1-byte payload, one byte XORed with `0x01`, footer not patched. The changed event is read back with no error: "a changed event was read back from the encrypted binlog without an error (event 2, 1 byte(s) changed at payload offset 0, its CRC32 invalid, so only a replica checking it notices)".
3. With the footer patched: "… its CRC32 valid, so a replica accepts it".

**Update (2026-11-16):** the binlog metadata is not authenticated either, which makes the forgery simpler. `StorageNeverServesABinlogStrippedOfEncryption` replaces an encrypted binlog's data with plaintext events of the attacker's choosing and removes the encryption record from its metadata; PBS serves the plaintext without an error, no keystream or CRC32 arithmetic needed. A binlog whose metadata names another KEK of the keyring does fail to read (`StorageNeverDecryptsWithAnotherKek` passes). Storage files are also world-readable or world-writable depending on the umask (PBS-129), which widens who can do this.

### Impact

- An attacker with write access to the storage (a shared file system, a misconfigured S3 bucket policy, a compromised backup copy that is later restored) can alter replicated changes, for example a value in a row event or a statement in a query event, without the keyring. PBS streams the altered events to replicas, and a point-in-time recovery applies them. Encryption gives users a reasonable expectation that the stored data cannot be changed without the key.
- A blind change corrupts data silently on any replica that does not verify checksums. A targeted change needs the layout of the event, which is predictable for row events of a known table.
- Accidental corruption of encrypted data (bit rot, a faulty disk or object store) is not caught by PBS either.

### Expected behaviour

A change to encrypted binlog data is detected when it is read, and the read fails instead of streaming the changed data.

### Suggested fix

- Authenticate the data: an HMAC (keyed from the file key) per chunk or per checkpoint, recorded in the binlog metadata, or an AEAD mode with per-chunk tags. Random-access reads need per-chunk authentication rather than one tag for the whole file. This changes the storage format, so it needs a format version.
- Independently of encryption, verify each event's CRC32 in the sender when the FORMAT_DESCRIPTION announces CRC32 (the TODO in `indexed_event_block.cpp`). This catches accidental corruption and blind changes, though not a deliberately patched footer.
- Document that storage encryption is confidentiality-only until then.

**Update (2026-11-16, second pass):** `extra/qa/metadata_tamper_test.py` now edits every member of the stored metadata, one at a time (82 cases in position mode), and after each runs `list`, `fetch` and a `pull` dump. Malformed values, wrong types, GTID edits and index edits are refused cleanly, and nothing crashes or hangs, also with the ASan build. What is accepted: a `kek_id` naming another KEK of the keyring, a changed or zeroed data IV, and a changed wrapped file key or key-wrapping IV (a CTR-wrapped key has no integrity check). In each of these `fetch` exits 0 and appends 2,352 bytes under a key or IV nobody chose, and the binlog is no longer served. With the first entry removed from `binlog.index`, the next `fetch` takes that binlog for the leftover of an interrupted purge and deletes it and its metadata. PBS-136, PBS-137 and PBS-143 hold what the same sweep found beyond that.

**Update (2026-11-16, end to end):** reproduced with a MySQL 8.4.8 replica of `pull`. The source commits one row with a known 64-byte value into an encrypted storage (AES-256-CTR). In the stored ciphertext, the value's bytes inside the WRITE_ROWS event (at offset 622, 108 bytes long) are XORed with (old value XOR new value) and the event's CRC32 footer with `crc32(delta) XOR crc32(zeros)`: 68 bytes changed, no key used. The replica then holds `FORGED-VALUE-9999…` where the source has `HONEST-VALUE-0001…`; its receiver and applier are `ON` with no error, and `pull` logs none. Without the footer patch the replica's receiver stops with error 13122 (`Relay log write failure: could not queue event from source`) and applies nothing, while `pull` still serves the event without noticing: the replica's own checksum verification is the only check there is.

**Update (2026-11-16, fourth pass):** what the edits do to `purge_binlogs` and the search commands (`extra/qa/purge_search_tamper_test.py`, plain and encrypted storage of six binlogs; an untampered storage answers every boundary case correctly). **Purge deletes what was not asked for.** With the entries of binlogs 1–5 removed from `binlog.index`, `purge_binlogs binlog.000001` answers with an error ("target binlog name is not present") and has deleted binlogs 1–5 and their metadata: the start-up recovery takes everything below the first index entry for the leftover of an interrupted purge (`storage_core.cpp:840-904`) before the target is checked. With the index reordered to 1,2,6,3,4,5, `purge_binlogs binlog.000003` answers success and removes 1, 2, 6 and 3: victims are the index prefix up to the target (`storage_core.cpp:352-385`), not the lower sequence numbers the README promises, and nothing checks the order of the index. With `size` of the newest binlog lowered from 1,400 to 630, any purge, also one that is refused, truncates it (`recover_binlog_file_size`, `storage_core.cpp:1223-1254`); in GTID mode the two cut transactions stay lost, as the metadata still lists their GTIDs. When that binlog is a symlink, the file outside the storage is truncated (PBS-130). **Search sends a restore to the wrong files, with exit 0.** `min_timestamp` of binlog 2 set to 2099: every `search_by_timestamp` returns only binlog 1; replaying it gives 3 rows where the true state at that time has 11. An index with two entries swapped is returned in that order, and a replay with `--include-gtids` ends with a counter of 9 for 11. `added_gtids` of binlog 2 widened to 1-100000: `search_by_gtid_set` for GTIDs 1-14 returns binlogs 1 and 2 for the true 1–4 (6 rows for 11). Refused correctly: index entries with paths, duplicates, unknown names, raised sizes, unreadable metadata in purging mode.

**Update (2026-11-17):** the purge and search consequences are the same on S3 (`purge_search_tamper_test.py --storage s3`, edits made with signed PUTs): 22 of the 23 file-storage failures in GTID mode, the symlink case aside. A lowered `size` makes a refused purge truncate the object (1,400 to 630 bytes, one PUT). Nothing reaches outside the storage's prefix: index entries and purge targets with `..`, absolute keys or separators are refused, and canary objects under sibling prefixes were never created, changed or deleted, although the test gateway resolves `..` inside keys.

**Update (2026-12-08):** since PBS-165 a start in GTID mode opens a new binlog instead of appending to the last one. The `index_reordered_pair` edit no longer leads to an append in GTID mode, and that case passes. The CTR edits listed in this ticket still get past `fetch`, and so do the GCM and format edits that it used to refuse ([[109]]).

### Tests

`StorageDetectsTamperingWithEncryptedBinlogData` in `tests/storage_property_test.cpp` (listed in `extra/qa/nightly/known_failures.txt`). It uses only what an attacker knows, the offsets of the events; the CRC32 patch is computed from the change alone. Since `732410b`: the cases `kek_id_other_existing`, `kek_id_other_existing_smaller`, `data_iv_changed`, `data_iv_zeroed`, `file_key_changed`, `key_iv_changed` and `index_first_entry_dropped` of `extra/qa/metadata_tamper_test.py` are known failures of this ticket. Since `299fec4`: `extra/qa/replica_tamper_test.py` (Thursdays in the nightly), case `forged_row`, a known failure of this ticket; `forged_row_bad_checksum` passes. Since `77aa813`: `extra/qa/purge_search_tamper_test.py` (Tuesdays in the nightly, gtid): 22 of its 64 cases fail in GTID mode and 18 of 54 in position mode, each on a plain and an encrypted storage; known failures of this ticket. Since `0442214`: `purge_search_tamper_test.py --storage s3` (Sundays in the nightly, gtid, cases `gtid/<case>/s3`).

@verified Verified on Linux (Ubuntu 24.04, GCC 14, debug build) on `pbt-init` @ `05be2e9` (upstream main @ `2b18690`), 2026-11-16, with the unpatched and the patched footer. Reproduced end to end with a MySQL 8.4.8 replica applying a forged row on 2026-11-16 (the update above; the nightly's debug build of 2026-11-15, `pbt-init` @ `299fec4`).
