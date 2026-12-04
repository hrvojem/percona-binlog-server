---
number: 78
anchor: s3plainhttp
title: An `http://` S3 endpoint is accepted without a warning, and the uploaded binlog data is not covered by the request signature
type: Improvement
component_line: security · binsrv (s3_storage_backend)
jira: PBS-154
jira_overview: PBS-154
status: open
status_text: Open
priority: Low
component: binsrv (s3_storage_backend)
related: PBS-126, PBS-134
reached: S3 storage with an `http://` endpoint URI, every mode
---
### Summary

The S3 backend takes `http` and `https` endpoint URIs alike (`s3_storage_backend.cpp:622-626`; line 713 derives the scheme, lines 247-248 set `Aws::Http::Scheme::HTTP`) and logs nothing about the difference. With `http` the binlog data, encrypted or not, and the metadata travel in clear.

### Measurements

A logging TCP forwarder between `fetch` and the local S3 gateway, on an `http://` endpoint:

- The secret key is never sent, and every request is signed (`Authorization: AWS4-HMAC-SHA256 …`); the access key id is in clear.
- All 25 object GET and PUT requests carry `x-amz-content-sha256: UNSIGNED-PAYLOAD` and no checksum or Content-MD5 header. A PUT signs only `content-length`, `content-type`, `host`, `x-amz-content-sha256` and `x-amz-date`.
- The log has only info lines, among them `endpoint: http://127.0.0.1:…`.

### Impact

- On an `http` endpoint, someone on the network path reads every binlog of an unencrypted storage.
- As the body is not part of the signature, they should also be able to replace the body of an upload with other bytes of the same length without the request being refused. This was confirmed later (the third-pass update below). With `https` the transport protects the body, and a self-signed endpoint certificate is refused (checked in PBS-134's test).

### Suggested fix

- Log a warning at start when the endpoint is `http`, or require an explicit setting to allow it.
- Sign the payload or send a checksum with uploads (the SDK's checksum settings), so that a changed body is refused by the server.
- Document that `http` endpoints are for local testing.

### Also checked

- Object keys are the configured prefix joined with the binlog name, with no check that the result stays under the prefix (`get_object_path`, `s3_storage_backend.cpp:923-927`). What keeps a name inside it is `composite_binlog_name` refusing `/`. In `hostile_source_test.py --storage s3`, every object created by the hostile names landed inside the test's prefix; the NUL and newline names of PBS-131 damage the storage there as on file storage.
- The backend never names an object version. On a bucket with versioning, purged binlogs and overwritten uploads would leave their old versions behind, which matters for the keystream tickets (32, 63). From the code; the local gateway runs without versioning.

**Update (2026-11-16, third pass):** changing an upload was run, with a proxy between `fetch` and the gateway that leaves everything signed untouched (`extra/qa/s3_upload_tamper_test.py`). The PUTs sign only `content-length;content-type;host;x-amz-content-sha256;x-amz-date` with `UNSIGNED-PAYLOAD`, and carry no Content-MD5 or checksum header; nothing in PBS compares the ETag or checksum the server returns. A row value replaced in the PUT of `binlog.000001` (event CRC32 recomputed): the server answers 200, `fetch` exits 0 without a warning, and the stored object keeps the attacker's 12 bytes with every event checksum valid. The `size` in the PUT of the binlog's metadata set to the start of the last transaction: accepted the same way; the next, untouched `fetch` in GTID mode truncates the object to 6,713 of 7,188 bytes and exits 0 without that transaction, for good (position mode fetches it again; one byte more or less makes later runs fail). A changed body in the GET response of a resumed `fetch` is appended to and uploaded again. The gateway does refuse a body that does not match a signed hash (400 `XAmzContentSHA256Mismatch`), so the gap is the client's choice of UNSIGNED-PAYLOAD. Multipart uploads (objects over 8 MB) were not tried.

### Tests

None in the repository. The capture was made with a scratch forwarder (`~/ws/qa/secaudit/d/s3logproxy.py` on the QA host; request heads in `~/ws/qa/secaudit/d/logs/s3proxy-*.log`). Since `eb0194d`: `extra/qa/s3_upload_tamper_test.py` (Fridays in the nightly): `put_body_changed`, `put_metadata_changed` and `get_body_changed` are known failures of this ticket.

@verified Request headers captured on Linux (Ubuntu 24.04, the nightly's debug build of 2026-11-15, AWS SDK C++ 1.11.774) against Versity S3 Gateway 1.8.0, 2026-11-16. Changing an upload in transit verified on `eb0194d` with the debug build, position and GTID mode (the third-pass update).
