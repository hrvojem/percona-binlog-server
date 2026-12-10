---
number: 17
anchor: s3upload
title: With checkpointing, the S3 backend uploads each binlog again in full at every checkpoint
type: Bug
component_line: performance · binsrv/storage (S3 backend)
jira: PBS-82
jira_overview: PBS-82
status: open
status_text: Open
priority: Medium
component: binsrv (s3_storage_backend)
reached: `fetch` / `pull` with S3 storage and `checkpoint_size` or `checkpoint_interval` set
---
### Summary

The S3 backend keeps the binlog being written in a local temporary file. Every `write_data_to_stream()` call (one per storage flush) appends to that file and then uploads the *whole* file as the S3 object (`s3_storage_backend.cpp:850-863`, `upload_tmp_stream_internal()` at `933-938`). With `checkpoint_size` or `checkpoint_interval` set, the storage flushes at every checkpoint, so a binlog of size <var>S</var> written with checkpoints every <var>C</var> bytes is uploaded about <var>S</var>/<var>C</var> times, growing each time: about <var>S</var>² / (2<var>C</var>) bytes in total.

### Measurements

One binlog of 64 MiB (64 transactions of 1 MiB), copied by `binlog_server fetch` into an empty S3 storage, with traffic counted by a proxy in front of the S3-compatible server. In every run the stored binlog was identical to the source's.

- no `checkpoint_size`: 10 PUT requests, 64 MiB uploaded (1.0× the binlog), 1.8 s;
- `checkpoint_size` 16M: 25 PUT requests, 160 MiB (2.5×), 2.4 s;
- `checkpoint_size` 4M: 81 PUT requests, 544 MiB (8.5×), 6.4 s;
- `checkpoint_size` 1M: 297 PUT requests, 2.03 GiB (32.5×), 21.8 s.

The ratios match the estimate: 64 / (2 × 1) = 32 for 1 MiB checkpoints.

### Impact

- For a binlog of the default `max_binlog_size` (1 GiB) with `checkpoint_size` 1M, the estimate is about 512 GiB uploaded and about 66,000 PUT requests per binlog (the client uploads in 8 MiB parts; the same estimate gives 288 for the 64 MiB run, which needed 297). At the measured local speed that is on the order of 90 minutes per binlog, so the Binlog Server falls behind any source that writes faster than that.
- S3 request charges, and transfer charges where they apply, grow with the square of the binlog size.
- Checkpointing exists to limit what a crash can lose (PBS-69); on S3 the cost of using it grows with the binlog size, so the setting that protects data most (small checkpoints) is the one that cannot keep up.
- Recovery has the same pattern: truncating the last binlog on start (`do_resize_object()`) downloads and uploads the whole object, as the TODO in that function notes.

### Expected behaviour

The data uploaded for a binlog stays proportional to its size (within a small factor) whatever the checkpoint settings, and the time a checkpoint takes does not grow with the size of the binlog written so far.

### Suggested fix

- Upload a binlog as an S3 multipart upload that grows with each checkpoint (one part per checkpoint, with parts of at least 5 MiB except the last), so each byte is uploaded once. Note that parts are not visible until the upload is completed, so readers (`pull`, the searches) and crash recovery need a design for the in-progress binlog, for example completing the upload at each checkpoint with `UploadPartCopy` of the existing object plus the new data.
- Alternatively, store each binlog as a series of objects (one per checkpoint) and join them on read or when the binlog is closed.
- At minimum, document the cost of `checkpoint_size` / `checkpoint_interval` with S3 storage, and warn at start when they are set with a small size on the S3 backend.

**Update (2026-11-16, third pass):** measured per checkpoint setting with `checkpoint_loss_test.py --storage s3`, a source committing about 2 MB/s. With `checkpoint_size` 64K a complete `fetch` of an 8.5 MB binlog uploads 375 MB in 93 PUTs (44 times the binlog); 1M uploads 39 MB; 16M and no checkpointing upload it once. At 64K `pull` cannot keep up with the source: killed at a random moment it had 3.4 MB (median) to 7.1 MB not recorded in 5 of 5 runs, against a bound of about 2.4 MB, and after SIGTERM 7.4 MB. So on S3 a small checkpoint size does not bound the loss; 1M and `checkpoint_interval` 1s stayed within their bounds (1.2 MB and 2.1 MB median). On file storage all settings did (median 12 KB at 64K).

### Tests

- `extra/qa/s3_upload_volume.py` runs the measurement above: it writes the same workload for each `checkpoint_size`, runs `fetch` through `extra/qa/s3_fault_proxy.py`, and reports the PUT requests and bytes uploaded for the binlog object.
- The `...OnS3` storage properties (`tests/storage_property_test.cpp`) and the MTR suite with the S3 backend pass, so the data is correct; the issue is only the volume and time.

@verified Measured on Linux (Ubuntu 24.04, GCC 14, debug build, AWS SDK C++ 1.11.774) against Versity S3 Gateway 1.8.0 on the same host, MySQL 8.4.8 as the source. The 1 GiB figures are extrapolated from these measurements, not measured. Open on upstream main @ `ee82afa`. Since `eb0194d`: `extra/qa/checkpoint_loss_test.py` (Tuesdays in the nightly on file storage, where it passes; the S3 run is manual and its two `pull/*/size_64K` cases fail).
