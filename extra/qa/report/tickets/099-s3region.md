---
number: 99
anchor: s3region
title: An `http[s]://` S3 storage URI cannot name a region: requests are always signed for `us-east-1`, so servers in any other region reject them
type: Bug
component_line: binsrv (s3_storage_backend)
jira: PBS-186
jira_overview: PBS-186
status: open
status_text: Open
priority: Medium
component: s3_storage_backend
related: PBS-154
reached: S3-compatible storage (endpoint URI) on a server whose region is not `us-east-1`, e.g. Garage with its default region, every mode
---
### Summary

The README presents the S3 backend as working with "AWS S3 or S3-compatible service like MinIO". An S3-compatible server is given as `http[s]://[<key>:<secret>@]<endpoint>[:<port>]/<bucket>/<path>`, and that form has no place for a region. Only the AWS form `s3://<bucket>.<region>/<path>` takes one. With an endpoint the client keeps the SDK default region, `us-east-1` (`src/binsrv/s3_storage_backend.cpp:240-253`), and SigV4 signs every request with that region in its credential scope. A server that checks the scope against its own region rejects every request, so the storage cannot be used at all.

### Steps to reproduce

1. Start Garage 2.5.0 with its default `s3_region = "garage"` (`extra/qa/s3_compat_servers.sh start garage garage`) and a bucket the key may write.
2. Run `fetch` with `"uri": "http://<key>:<secret>@127.0.0.1:3900/pbs-compat/storage"`.

`fetch` exits 1 at its first request:

```
cannot list objects in the specified bucket: <AuthorizationHeaderMalformed> - Authorization header malformed,
unexpected scope: '20261130/us-east-1/s3/aws4_request', expected: '20261130/garage/s3/aws4_request'
```

With Garage set to `us-east-1`, every case of `extra/qa/s3_compat_test.py` passes. MinIO, SeaweedFS and Versity S3 Gateway (the nightly's server) work only because they accept `us-east-1` by default.

### Impact

Any S3-compatible service that verifies the signing region and does not run as `us-east-1` cannot be used: Garage in its default setup, MinIO or Ceph RGW configured with another region, and hosted S3-compatible services with named regions. Operators have to change the server's region to suit PBS, which is often not theirs to change. The error comes from the server and does not point at PBS's configuration.

### Suggested fix

Let the endpoint form carry a region, either as a storage setting (`storage.region`) or in the URI (for example `http://…@host:port/bucket/path` plus `?region=`, which today is refused because the URI must have no query). Keep `us-east-1` as the default, and say so in the README.

### Tests

`extra/qa/s3_compat_test.py` run against Garage restarted with region `garage` (case `basic`); not in the nightly.

@verified Reproduced on 2026-11-30 with the nightly's debug build of 2026-11-30 (`pbt-init` at `6f30f59`, upstream `0e45db5`), Garage 2.5.0.
