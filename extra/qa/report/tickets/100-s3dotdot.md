---
number: 100
anchor: s3dotdot
title: `..` in an S3 storage path reaches the server unchanged: one configuration fails on MinIO and SeaweedFS and works on Garage
type: Bug
component_line: binsrv (s3_storage_backend)
status: open
status_text: Open
priority: Low
component: s3_storage_backend
related: PBS-78
reached: An S3 `storage.uri` whose path holds a `.` or `..` segment, every mode
---
### Summary

The path of an S3 storage URI is split into segments with `std::filesystem::path` and joined into the object key prefix as it is (`src/binsrv/s3_storage_backend.cpp:726-740`). `.` and `..` segments are neither resolved nor refused, so a prefix such as `x/../y` is sent to the server, and each server does something different with it.

### Steps to reproduce

Run `fetch` with `"uri": "http://<key>:<secret>@<endpoint>/pbs-compat/run/x/../y"` (`extra/qa/s3_compat_test.py`, case `prefixes`):

- MinIO (RELEASE.2025-10-15T17-29-55Z): the first listing fails, `XMinioInvalidResourceName` "Resource name contains bad components such as ".." or "."".
- SeaweedFS 4.54: the listing works, the first upload fails with `InvalidRequest`.
- Garage 2.5.0: `fetch` exits 0 and stores the objects under the literal key prefix `run/x/../y/`; `list` finds them.

A `//` in the path is folded into one `/` on every server (`x//y` is stored as `x/y`), so empty segments are normalised while dot segments are not.

### Impact

A configuration that works against one S3 server fails against another, or after a migration from Garage to MinIO the storage is under a key nobody can reach through ordinary tools (most clients and FUSE mounts resolve `..`, so the objects seem missing). No security impact found: the prefix is the operator's own configuration.

### Suggested fix

Refuse `.` and `..` segments in the S3 storage path with a clear message ("the storage path must not contain '.' or '..' segments"), as for other invalid URIs.

### Tests

`extra/qa/s3_compat_test.py`, case `prefixes`, against all three servers (records each outcome); not in the nightly.

@verified Reproduced on 2026-11-30 with the nightly's debug build of 2026-11-30, in position and GTID mode.
