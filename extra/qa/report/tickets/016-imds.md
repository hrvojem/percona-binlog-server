---
number: 16
anchor: imds
title: Every start with S3 storage outside EC2 waits about 6 seconds for the EC2 metadata service
type: Bug
component_line: binsrv/storage (S3 backend)
jira: PBS-84
jira_overview: PBS-84
status: open
status_text: Open
priority: Medium
component: binsrv (s3_storage_backend)
reached: Every operation mode with an S3 storage backend, on hosts outside AWS EC2
---
### Summary

`s3_storage_backend::aws_context` default-constructs its `Aws::S3Crt::ClientConfiguration` (`s3_storage_backend.cpp:196`). The SDK's default client configuration resolves its settings through the EC2 instance metadata service (IMDS) at `169.254.169.254` unless that is disabled. On a host outside EC2, nothing answers, so creating the S3 backend waits for those requests to time out. This happens even when the storage URI names the region (`s3://bucket.region/...`) or an S3-compatible endpoint (`http[s]://host:port/bucket/...`), where nothing needs to be looked up.

### Measurements

Ubuntu 24.04 host outside AWS, S3-compatible server on `127.0.0.1:9000`, debug build:

- `binlog_server search_by_timestamp` on an empty S3 storage: 6.4 s (two runs: 6.48 s and 6.42 s), with the expected `Binlog storage is empty` result;
- the same with `AWS_EC2_METADATA_DISABLED=true`: 0.4 s (0.42 s and 0.41 s);
- creating 100 S3 backends with endpoint and region URIs (the property test `S3StorageUriMatchesModel`): 166 s by default, 22 s with IMDS disabled, about 1.4 s per backend;
- `curl http://169.254.169.254/latest/meta-data/` on that host gets no answer (timeout).

### Impact

- Every `binlog_server` invocation with S3 storage outside EC2 (on premises, other clouds, S3-compatible storage such as MinIO or Ceph) starts several seconds late. That includes the short-lived modes that tools and scripts call often: `search_by_timestamp`, `search_by_gtid_set`, `list` and `purge_binlogs`.
- `fetch` started periodically (for example from cron) pays the same delay on every run.
- Where traffic to `169.254.169.254` is silently dropped instead of refused, the delay depends on the SDK's timeouts and retries.
- The requests to the metadata address can also show up as unexpected connection attempts in network monitoring.

### Expected behaviour

When the storage URI gives an endpoint or a region, and the credentials come from the URI, creating the S3 backend makes no requests to the instance metadata service. Only the `s3://bucket/...` form without a region needs a lookup, and that one goes to S3 (`GetBucketLocation`).

### Suggested fix

Construct the client configuration with IMDS disabled, for example `Aws::Client::ClientConfigurationInitValues init{}; init.shouldDisableIMDS = true;` passed to the `S3CrtClientConfiguration` constructor, or set `configuration_.disableIMDS = true` before it is used. If metadata lookups are wanted on EC2 (for example for instance-profile credentials), make them depend on the URI having neither credentials nor an endpoint or region. Until then, the README could mention `AWS_EC2_METADATA_DISABLED=true` as a workaround.

### Tests

- The property test `S3StorageUriMatchesModel` (`tests/config_value_property_test.cpp`) creates one S3 backend per test case without network access to S3. Its run time shows the delay: 166 s for 100 cases, 22 s with `AWS_EC2_METADATA_DISABLED=true`.
- The `...OnS3` storage properties (`tests/storage_property_test.cpp`) run at about 9 seconds per test case, largely because of this delay in every storage instance they create.

@verified Verified on Linux (Ubuntu 24.04, GCC 14, debug build, AWS SDK C++ 1.11.774) with the timings above, against Versity S3 Gateway 1.8.0 as the S3-compatible server. The SDK version in use has both `ClientConfigurationInitValues::shouldDisableIMDS` and `ClientConfiguration::disableIMDS`. Open on upstream main @ `ee82afa`.
