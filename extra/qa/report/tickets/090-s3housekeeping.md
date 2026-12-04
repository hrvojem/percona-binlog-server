---
number: 90
anchor: s3housekeeping
title: S3 backend: a failed start-up resize leaves a copy of the binlog in the buffer directory, and objects ending in `.tmp` below the prefix are deleted at start
type: Bug
component_line: binsrv (s3_storage_backend, storage_core)
status: open
status_text: Open
priority: Low
component: binsrv (s3_storage_backend, storage_core)
related: PBS-138, PBS-82
reached: S3 storage; a failing upload while the last binlog is truncated at start, or other data kept below the storage's prefix
---
### Summary

- **Buffer copy.** `do_resize_object` downloads the object into a file in `fs_buffer_directory`, truncates it and uploads it; the file is removed only on the success path (`s3_storage_backend.cpp:802-808`). When the upload fails, the start fails and the copy stays.
- **Nested `.tmp` objects.** The S3 listing has no delimiter and returns keys below the prefix at any depth (`s3_storage_backend.cpp:415-491`, `532-553`), and `remove_temporary_objects` (`storage_core.cpp:635-668`) deletes every one that ends in `.tmp`. The filesystem backend refuses a storage that contains a directory.

### Reproduction

1. Lower `size` in the last binlog's metadata and answer the PUT of that binlog with HTTP 500: `purge_binlogs` (or `fetch`) exits 1 with "cannot put object into S3 bucket", the object is unchanged, and `fs_buffer_directory` holds a new file of the truncated size (543 bytes here). Every failed start adds one.
2. Put `<prefix>/sub/upload.tmp` into the bucket and run `purge_binlogs binlog.000002`: it answers success and the object is gone. A nested object with another name makes every start for writing fail ("storage contains an object that is not referenced in the binlog index").

### Impact

- Under a restart loop during an S3 outage the buffer directory fills with copies of up to the whole newest binlog, in plaintext for an unencrypted storage (PBS-138 describes who can read that directory).
- The `.tmp` deletion stays inside the prefix and matters only where other data lives below it.

### Suggested fix

- Remove the buffer file on every path (a scope guard), and clean stale files of the instance's own buffer directory at start.
- List with a delimiter, or ignore keys that contain a separator after the prefix.

### Also checked

Nothing reaches outside the prefix (see the update of PBS-126). A purge whose DELETE requests keep failing answers "warning" after about 30 s per object and leaves a consistent storage; one killed half way does too, and the next `fetch` removes the leftovers. A source that keeps dropping the connection causes about 60 reconnects a minute and no uploads.

### Tests

Since `0442214`: `extra/qa/purge_search_tamper_test.py --storage s3`, cases `s3_size_tail_lowered_upload_fails` and `s3_purge_nested_tmp`, known failures of this ticket.

@verified Verified on Linux (Ubuntu 24.04, GCC 14, debug builds: the nightly's of 2026-11-15 and the merge of upstream `4717df9`; harnesses of `pbt-init` @ `0442214`) with MySQL 8.4.8, 2026-11-17. Versity S3 Gateway behind `s3_fault_proxy.py`; real AWS S3 was not tested.
