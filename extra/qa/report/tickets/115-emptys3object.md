---
number: 115
anchor: emptys3object
title: An empty object cannot be read from S3-compatible servers that omit ActualObjectSize
short_title: Empty S3 objects unreadable on Garage, SeaweedFS and VersityGW ("InvalidRange")
type: Bug
component_line: storage (s3_storage_backend)
status: open
status_text: Open
priority: Low
component: s3_storage_backend.cpp
related:
reached: Any S3 storage operation that reads a zero-byte object (a truncated binlog metadata file, binlog.index or binlog) on Garage, SeaweedFS or VersityGW
---
### Summary

`s3_storage_backend` reads objects with the AWS CRT client's GetObject and no `Range` header (`get_object_internal()` sets one only for a partial range). The CRT client still splits the download into parts: its first request asks for `bytes=0-8388607`. For a zero-byte object every S3 server answers that with `416 InvalidRange`. aws-c-s3 (0.11.5 here, SDK 1.11.774) treats this as an empty object and retries without a range only when the XML error carries `<ActualObjectSize>0</ActualObjectSize>` (`s_check_empty_file_download_error()` in `s3_auto_ranged_get.c`). AWS S3 and MinIO send that element; Garage, SeaweedFS and VersityGW (the nightly's S3 server) do not. On those servers, any zero-byte object cannot be read.

PBS itself never writes an empty object: on S3 a new binlog is first uploaded with its magic, and the index and metadata are never empty. So normal operation is not affected (the S3 compatibility runs pass on all four servers). The effect is on damaged storage: a binlog metadata file truncated to zero bytes is rejected with

`cannot get object from S3 bucket: <InvalidRange> - Unable to parse ExceptionName: InvalidRange Message: The requested range is not satisfiable (… ResponseCode 416): AWS_S3_CRT_100`

instead of an error about the unreadable metadata, as on file storage and on AWS or MinIO. The message points the operator at the S3 server, not at the damaged file.

### Steps to reproduce

1. On Garage, SeaweedFS or VersityGW: `aws s3api put-object --bucket B --key empty --body /dev/null`.
2. A plain GET (`aws s3api get-object --bucket B --key empty out`) returns `ContentLength: 0`. The same with `--range bytes=0-8388607` returns `InvalidRange`, and the 416 body has no `ActualObjectSize`. MinIO's has `<ActualObjectSize>0</ActualObjectSize>`.
3. Truncate one binlog's `.json` metadata on an S3 storage to zero bytes and open the storage (`binlog_server list`, `fetch` or `pull`): the error is the InvalidRange one above on Garage, SeaweedFS and VersityGW.

### Expected behaviour

A zero-byte object is read as empty on every S3-compatible server, so a damaged file is reported as damaged. Two options: look the size up first (the TODO in `get_object_into_byte_buffer()` already suggests HeadObject), or retry a full-object GET without the CRT's ranged parts when the first one fails with InvalidRange.

### Tests

Found by `storage_property_test` `StorageOpeningOfDamagedFilesFailsCleanlyOnS3` in the nightly on 2026-12-15 (input: an encrypted position-mode storage, one binlog metadata file truncated to 0 bytes). PBS's open rejected the storage with the error above, which the property accepts as a clean rejection. The test then failed in its own helper, which read the same empty object back through the S3 backend. The helper now takes zero-byte objects from the object listing instead of reading them. On 2026-12-17 the saved input was replayed on VersityGW, MinIO and Garage: it failed on VersityGW and Garage, and passed on MinIO. After the helper change it passes on all three.

@verified Reproduced on 2026-12-17 at `bb91478` (debug build, VersityGW, MinIO, Garage and SeaweedFS on test-infra).
