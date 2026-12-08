---
number: 63
anchor: transplantedrecord
title: An encryption record copied from another binlog is accepted, and new data reuses that binlog's AES-CTR keystream
type: Bug
component_line: security · binsrv (storage_core)
jira: PBS-137
jira_overview: PBS-137
status: open
status_text: Open
priority: Medium
component: binsrv (storage_core)
related: PBS-104, PBS-126
reached: An encrypted storage that someone can write to without holding the keyring; the next `fetch` / `pull` that resumes its last binlog
---
### Summary

A binlog's wrapped file key is not bound to the binlog it belongs to: `decrypt_file_key()` (`storage_core.cpp:1402-1433`) unwraps whatever envelope the metadata holds, with no binlog name in the wrapping (for a GCM KEK the tag covers the wrapped key only). The whole `encryption` member of binlog A's metadata can therefore be copied into the last binlog's metadata. PBS accepts it, and everything it appends to the last binlog is encrypted with A's file key and IV at the same byte offsets, which is the keystream that already encrypted A (`write_data_to_stream()`, `cipher_context::create_with_offset()`, `storage_core.cpp:1446-1454`).

PBS-104 describes keystream reuse as the result of a crash. Here someone with write access to the storage causes it at will, and in every replication mode.

### Reproduction

1. `fetch` into an encrypted storage: `binlog.000001` (6,012 bytes) and, after `FLUSH BINARY LOGS`, `binlog.000002` (600 bytes).
2. Copy the `encryption` member of `binlog.000001.json` into `binlog.000002.json`.
3. Insert rows with a marker on the source and run `fetch` again: it exits 0, and `binlog.000002` grows to 1,756 bytes. The marker is not readable in the file.
4. Take the keystream of `binlog.000001` at offsets 600 to 1,755 (its ciphertext XOR its plaintext, which the source's own `binlog.000001` gives) and XOR it with the appended bytes of `binlog.000002`: all 1,156 bytes equal the source's `binlog.000002`, marker included.

### Update (2026-11-16): two more ways to the same keystream

- **The block counter in the stored IV** (both modes, no second binlog needed). The data IV is in the metadata too, and its low 8 bytes are the block counter that `create_with_offset()` adds the file offset to. Lowering it by size / 16 (for example `…A20D07EF` to `…A20D0730`) makes the data appended at the end of the binlog use the keystream of its start: all 2,352 appended bytes decrypt with keystream taken from the same binlog 3,056 bytes lower. `fetch` exits 0; `pull` then no longer serves that binlog. The start of every binlog (magic, FORMAT_DESCRIPTION, PREVIOUS_GTIDS_LOG) is largely predictable, so little has to be known.
- **A lowered `size`**, the variant this ticket first described from the code. It was run and holds only in GTID mode with `replication.rewrite`: the start-up recovery truncates the binlog to the edited size (3,332 to 1,392 bytes), `fetch` exits 0, and at all 1,940 offsets written a second time the old ciphertext XOR the new one equals the old plaintext XOR the new one. The cut-off transactions are also lost: `added_gtids` still lists them, so they are not fetched again. Without rewrite it does not work: in position mode the source sends the same bytes again (the ciphertext does not change), and in GTID mode `fetch` truncates the binlog and then stops with `unexpected next event position in the event common header` at every start, which leaves the storage stuck but reuses nothing.

### Impact

- Binlog plaintext is highly structured (magic, FORMAT_DESCRIPTION, event headers, table maps), and an attacker with any account on the source knows the plaintext of their own transactions. Known plaintext in one binlog gives the keystream for the same offsets in the other, so data written later, by other users, can be decrypted without the keyring.
- As with PBS-136, nothing is reported.

### Expected behaviour

An encryption record is valid only for the binlog it was generated for, and a keystream range is never used for two different plaintexts.

### Suggested fix

- Bind the wrapped key to the binlog: the binlog name as additional authenticated data of the key wrap, or a MAC over the metadata (PBS-126).
- Never continue a CTR stream under a record PBS did not just generate, or after a truncation: rotate to a new binlog with a fresh key and IV (PBS-104's fix).

**Update (2026-11-16, third pass):** the same edits in rewrite mode (`rewrite_attack_test.py`). A record copied from `rw.000001`: 264 appended bytes decrypt with that binlog's keystream. The IV counter lowered by 64 blocks: 852 appended bytes repeat the file's own keystream from 1,024 bytes lower. `size` lowered to the start of the last transaction: 403 bytes are encrypted over the same offsets, the cut-off transaction is never fetched again, and a replica of `pull` ends with 74 of the source's 82 rows.

### Update (2026-12-08): the transplant is position mode only

Since PBS-165 a start in GTID mode opens a new binlog with a key of its own instead of appending under the transplanted record, so `metadata_tamper_test gtid/transplant_encryption` passes on `7ca9067`. Position mode and the lowered-`size` variant are unchanged. See also [[109]].

### Tests

`extra/qa/metadata_tamper_test.py`, case `transplant_encryption` (added in `7746110`; Tuesdays in the nightly, position mode), listed in `extra/qa/nightly/qa_known_failures.txt`. It fails the same way in GTID mode. Since `732410b` the test also has `data_iv_counter_lowered` (both modes) and `size_rewrite` (GTID mode), known failures of this ticket; `size` without rewrite passes. Not added: a variant of `run_keystream_property` in `tests/storage_property_test.cpp`. Since `eb0194d`: `extra/qa/rewrite_attack_test.py`, cases `storage_tail_encryption_transplanted`, `storage_tail_iv_lowered` and `storage_tail_size_lowered`, known failures of this ticket.

@verified Verified on Linux (Ubuntu 24.04, GCC 14, the nightly's debug build of 2026-11-15; `pbt-init` @ `384d200` changes no product code after it, upstream main @ `2b18690`) with MySQL 8.4.8 in position mode, 2026-11-16. The update's two variants verified on `732410b` with the same build, also on S3 and with the ASan build.
