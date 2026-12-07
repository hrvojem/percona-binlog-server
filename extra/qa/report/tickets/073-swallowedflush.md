---
number: 73
anchor: swallowedflush
title: When the final flush fails, `fetch` logs "successfully fetched everything" and exits 0 with nothing stored
type: Bug
component_line: data loss · binsrv (storage), operations (collector_context)
jira: PBS-143
jira_overview: PBS-143
status: partly
status_text: Partly fixed (PBS-150, PBS-165)
article_status: Open; partly fixed upstream in `0e45db5` (PBS-150, `fetch`) and by the PBS-165 merge `7bf911f` (`pull` on a signal, file storage); S3 not re-checked
priority: High
component: binsrv (storage), operations (collector_context)
related: PBS-83, PBS-126
reached: `fetch` at EOF or `pull` on SIGTERM / SIGINT, with or without checkpointing, whose flush at exit fails: a full disk, an I/O error, failing S3 uploads, or binlog metadata that makes the encryption setup fail
---
### Summary

Without `checkpoint_size` / `checkpoint_interval`, `fetch` keeps what it receives in memory and writes it when the storage object is destroyed: `collector_context::receive_binlog_events()` returns at EOF without flushing (`collector_context.cpp:184-187`), and the flush happens in `storage::~storage()`, which catches and drops every exception (`storage.cpp:68-78`). When that flush throws, nothing is stored, nothing is logged, the last log line is `successfully fetched everything and disconnected`, and the exit code is 0.

### Reproduction

1. `fetch` into an encrypted storage. Change the data cipher name in the last binlog's metadata to something that is not a CTR cipher, for example `"cipher": "ROT13"`.
2. Write two transactions on the source (2,352 bytes of binlog) and run `fetch`: exit 0, `successfully fetched everything and disconnected`, no error or warning in the log.
3. `list` shows the binlog at its old size, 3,068 bytes: none of the 2,352 bytes was stored. Every later `fetch` does the same.
4. With `checkpoint_size` 1, the same edit makes `fetch` exit 1 with `in cipher context creation with offset the specified cipher is not a CTR cipher`: the error exists, only the flush at exit hides it.

Sixteen edits end this way: a cipher name of CBC, ECB, GCM, a smaller key size or an unknown name; a data IV, wrapped key or key-wrapping IV of the wrong length; a missing key-wrapping IV; a tag added to a CTR-wrapped key; and, with a GCM KEK, a changed wrapped key, tag or IV (the GCM tag does detect the change; only the report is lost). The same on file storage, on S3 and with the ASan build, in position and GTID mode.

### Impact

- The backup stops advancing while every run reports success: a cron `fetch` and anything that watches its exit code or log see nothing wrong.
- The trigger does not have to be tampered metadata: a full disk, an I/O error or an S3 outage at that flush is hidden the same way (see the update below). Faults that hit a flush at a rotation are reported, which is why the fault sweeps of PBS-81, PBS-83 and PBS-85 did not show this.

### Update (2026-11-16): a full disk or a failing upload is hidden too

Run with ordinary faults instead of tampered metadata, on a storage without encryption. A first `fetch` stores one binlog (2,906 bytes), the source commits more transactions without a rotation (5,390 bytes), and a second `fetch` runs with a persistent fault on its final flush:

- **Disk, 12 cases:** ENOSPC or EIO on the write or the fsync of the binlog data, and on the open, write, fsync or rename of the binlog metadata. Every one: exit 0, last log line `successfully fetched everything and disconnected`, recorded size still 2,906. With the write failing the file is unchanged; in the other cases the data is in the file (5,390 bytes) but the metadata still says 2,906, so the next start truncates it.
- **S3, 4 cases:** every PUT of the binlog object, or of its metadata, answered with HTTP 500 or its connection reset (more than the SDK retries). Every one: exit 0 and the same success line, recorded size still 2,906.
- In all 16 the next `fetch` without a fault stores an exact copy, so nothing is lost while the source still has the binlog. While the fault lasts, every run reports success and stores nothing.

So a cron `fetch` on a full disk, or during an S3 outage, looks healthy for as long as the fault lasts, and the binlogs the source purges meanwhile are gone from the backup without any run having failed. Priority raised from medium to high.

### Expected behaviour

A `fetch` that could not store what it received exits 1 and logs why.

### Suggested fix

- Flush explicitly before `fetch` and `pull` report success (a `close` / `flush` call whose errors propagate), and keep the destructor's flush only as a last resort that logs what it drops.
- Validate the encryption record (cipher name, IV and key lengths, the unwrapped key) when the binlog's metadata is loaded, so a record that cannot be used is refused at start.

**Update (2026-11-16, third pass):** the dropped error is not limited to `fetch` without checkpointing. `pull` stopped by SIGTERM or SIGINT returns from `receive_binlog_events()` without flushing (`collector_context.cpp:178-187`), logs `successfully shut down after receiving a termination signal` (`pull_operation.cpp:171-174`) and exits 0; with ENOSPC on the data write or on saving the metadata at that moment, 0 of 2,275 new bytes are recorded. Checkpoints do not close it: a fault at a checkpoint flush is reported (exit 1), but with `checkpoint_size` or `checkpoint_interval` the flush at exit is still the destructor's, so the tail after the last checkpoint is lost with exit 0 (`fetch` at EOF and `pull` on SIGTERM; the last 2,275 of 303,103 bytes). A single failing write is enough: with only the second write of the final flush failing once, the data is written, its metadata is not, and `fetch` exits 0. All of this is the same on S3, including a failing write to the local buffer file. 11 new failing cases on file storage and 11 on S3. Reported correctly: a failing flush at a rotation or after a read timeout in a running `pull` (it exits 1 and never keeps running without storing), every fault while a first `fetch` creates the storage, and `purge_binlogs` (status "warning" or "error"). When the log file can no longer be written, later lines, errors included, are dropped silently (`file_logger.cpp:37-40`); the exit code stays right.

### Update (2026-11-24): fixed for `fetch`, still open for `pull` stopped by a signal

Upstream `0e45db5` (PBS-150) makes `fetch` flush explicitly when the source ends the stream, so the flush at exit no longer happens only in the storage destructor. A failing final flush of `fetch` now ends with exit 1 and its error (for example `the specified cipher is not a CTR cipher`, `cannot finalize cipher context`) instead of "successfully fetched everything".

- **Fixed:** all 16 tampered-metadata cases of `metadata_tamper_test.py` pass in the nightly of 2026-11-24, and `final_flush_test.py` passes 37 of its 44 cases: every `fetch` disk case (ENOSPC / EIO on the data or the metadata) and the partial-flush cases.
- **Still open:** `pull` stopped by SIGTERM or SIGINT (`pull_sigterm/*`, `pull_sigint/*`, `checkpoint/pull/*/final_flush/*`) still returns from `receive_binlog_events()` without flushing, logs `successfully shut down after receiving a termination signal` and exits 0 while the tail is not recorded.
- **Not re-run:** the S3 cases (they need the S3 fault proxy, which the nightly does not run).

The status stays open until `pull` also flushes explicitly on a signal; the first suggested fix covers that.

### Tests

`extra/qa/metadata_tamper_test.py` (added in `732410b`; Tuesdays in the nightly), cases `cipher_cbc`, `cipher_ecb`, `cipher_gcm`, `cipher_weaker`, `cipher_unknown`, `data_iv_shortened`, `file_key_shortened`, `key_iv_shortened`, `key_iv_removed`, `key_tag_added`, `kek_id_other_existing_gcm`, `gcm_file_key_changed`, `gcm_key_tag_changed`, `gcm_key_tag_shortened`, `gcm_key_tag_removed` and `gcm_key_iv_changed`, listed in `extra/qa/nightly/qa_known_failures.txt`. Each fails its check that, after a `fetch` that exits 0, `pull` serves an exact copy of the source's binlog. Since `299fec4`: `extra/qa/final_flush_test.py` (Saturdays in the nightly), 12 disk cases with the `fsfault` library, known failures of this ticket; its 4 S3 cases need `--s3-fault-proxy` and are not run by the nightly. Since `eb0194d`: `extra/qa/final_flush_test.py` has 44 cases on file storage (23 fail) and 33 with `--s3-fault-proxy` (15 fail): `pull_sigterm/*`, `pull_sigint/*`, `checkpoint/*/final_flush/*`, `partial/fetch/final_flush/write_2` and `s3_buffer/write/on_s3` are known failures of this ticket.

### Update (2026-12-07): fixed for `pull` on file storage by the PBS-165 merge

On the merge of `7bf911f`, `pull` stopped by SIGTERM or SIGINT now exits 1 and logs `cannot write data to the underlying stream file` when its final flush fails. Re-checked on the merged debug build with MySQL 8.4.8 in `final_flush_test`, position and GTID mode: `pull_sigterm/data`, `pull_sigterm/metadata`, `pull_sigint/data` and `checkpoint/pull/{size,interval}/final_flush/data` all give REPORTED, and the next `pull` without a fault stores everything. The change most likely comes from the new `collector_context::finalize()`, which writes a STOP event and lets the flush error propagate. The S3 variants (`/on_s3`) were not re-run and stay known failures. GTID mode of `final_flush_test` needed the harness to judge rewrite-mode storages by GTIDs; it joins the nightly on Thursdays.

@verified Verified on Linux (Ubuntu 24.04, GCC 14, the nightly's debug build of 2026-11-15, `pbt-init` @ `732410b`, upstream main @ `2b18690`) with MySQL 8.4.8, 2026-11-16, in position mode on file storage; the same results in GTID mode, on S3 (Versity S3 Gateway) and with the ASan build. The update's disk and S3 faults verified with `final_flush_test.py` on the same build (`pbt-init` @ `299fec4`), position mode, file storage and Versity S3 Gateway behind `s3_fault_proxy.py`. `pull` stopping on a signal, the flush at exit with checkpoints and the single failing write verified on `eb0194d` with the same build (the third-pass update).
