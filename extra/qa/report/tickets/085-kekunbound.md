---
number: 85
anchor: kekunbound
title: A KEK id is not bound to its key bytes: with the keyring edited or a wrong one restored, new data is silently stored under a key the operator did not choose
type: Bug
component_line: security · data loss · binsrv (storage_core, keyring)
jira: PBS-161
jira_overview: PBS-161
status: open
status_text: Open
priority: High
component: binsrv (storage_core, file_keyring, keyring_record)
related: PBS-126, PBS-136, PBS-137, PBS-143
reached: An encrypted storage with a CTR KEK (or any KEK the operator rotates to) whose keyring file someone else can write, or a wrong keyring backup with the right ids
---
### Summary

The storage refers to a KEK by its id only. `initialize_storage_encryption` and `validate_binlog_encryption_record` check that the keyring contains the id (`src/binsrv/storage_core.cpp:926-957`, `1206-1222`); nothing stores a fingerprint or check value of the key, and a file key wrapped with a CTR, CBC or ECB KEK has no integrity (`decrypt_file_key`, `1424-1456`). A keyring whose record has the right id and other key bytes is therefore accepted, and `generate_binlog_encryption_record` (`1341-1422`) wraps new file keys with whatever bytes it holds. The keyring file is accepted with any mode or owner, also as a symlink (`file_keyring.cpp:72-78`).

### Reproduction

1. **Keyring edited.** Overwrite the 64 hex digits of the active CTR KEK's `data_hex` in the keyring file (same id, same cipher; write access is enough, the old key need not be known). `list` exits 0, `fetch` exits 0, nothing is logged. All 2,870 bytes stored afterwards (the tail appended to the open binlog and the whole next binlog) decrypt with the attacker's key and the stored metadata, and none with the operator's keyring.
2. **GCM KEK.** The same edit is caught at the first append to the open binlog (exit 1, "cannot finalize cipher context", which does not mention the keyring). It is not caught once the operator rotates: overwrite the bytes of a KEK no binlog uses yet, the operator sets `kek_id` to it, `fetch` exits 0, and the new binlog is readable only with the attacker's bytes.
3. **Cipher name.** A record's cipher changed from CBC to CTR is accepted: two `fetch` runs exit 0 and store 5,740 bytes the original keyring cannot read. Six other cipher changes are refused at the first append.
4. **Wrong keyring backup** (right id, other bytes, CTR KEK). `list` exits 0; three `fetch` runs exit 0 and store 8,610 bytes, none readable with the right keyring; every further run adds more. With the right keyring back, `fetch` exits 0 and keeps appending to a binlog that is then half one key, half the other; `pull` serves the first binlog and drops every client inside the second ("invalid event code in event header"); a replica shows no error. With a GCM KEK the wrong keyring is refused three times and nothing is written.

### Impact

- Someone with write access to the keyring file or its directory, and read access to the storage, reads everything stored after the edit, while the operator can no longer read it. Every run reports success. Unlike PBS-126, PBS-136 and PBS-137 this needs no write access to the storage.
- An honest mistake (the wrong keyring restored) silently writes an unbounded amount of data that the tools can never read or serve again. By hand it can be decrypted with both keyrings; otherwise the storage has to be fetched again while the source still has the binlogs.

### Expected behaviour

A keyring whose key for an id is not the one the storage was written with is refused at start, in every command, with a message that names the keyring and the KEK id.

### Suggested fix

- Store a key check value per KEK id in `metadata.json` and in each binlog's encryption record (for example an HMAC of a fixed label under the KEK) and verify it when the keyring is loaded and before any append.
- Wrap file keys with an authenticated mode whatever the KEK's cipher, with the binlog name as additional data (this also closes PBS-137).
- Refuse a keyring file that is writable by group or others, as MySQL does for its configuration.

### Also checked

KEK rotation works as an operator would expect: the open binlog stays under the old KEK, new binlogs use the new one, nothing is re-wrapped, and a cipher change behaves the same. With the old KEK removed, every command refuses the whole storage until the binlogs under it are purged (with the old KEK still present), and the message names neither the KEK nor a binlog. The keyring and the configuration are read once, at start. 93 malformed keyrings end in clean exits without key bytes in any message; 74 are refused (accepted and worth knowing: of two JSON members with the same name the last wins, an all-zero key, and `DES-EDE3-CBC` or `SM4-CTR` as KEK ciphers). Over 200 binlogs per KEK no file key, data IV or wrap IV repeats. No secret was found in the environment, command line, trace log or telemetry; in the memory of a running `pull` the source password has 2 copies, the listener password and every KEK of the keyring 1, and nothing is wiped or locked (no `OPENSSL_cleanse`, `mlock` or core-dump setting in `src/`).

**Update (2026-12-08):** in GTID mode, since PBS-165, a GCM KEK no longer catches a replaced key either. A start never unwraps the last binlog's key, so every start acts like the rotated case. `keyring_test gtid/a_kek_replaced_gcm` and `gtid/e_wrong_keyring_gcm` now fail; they are listed under [[109]].

### Tests

Since `0442214`: `extra/qa/keyring_test.py` (Tuesdays position, Thursdays gtid; 19 cases): `a_kek_replaced_ctr`, `a_kek_replaced_gcm_rotated`, `a_cipher_changed` and `e_wrong_keyring_ctr` are known failures of this ticket.

@verified Verified on Linux (Ubuntu 24.04, GCC 14, debug builds: the nightly's of 2026-11-15 and the merge of upstream `4717df9`; harnesses of `pbt-init` @ `0442214`) with MySQL 8.4.8, 2026-11-17. File storage, position and GTID mode; the same on the ASan and release builds. A keyring owned by another account was not tested.
