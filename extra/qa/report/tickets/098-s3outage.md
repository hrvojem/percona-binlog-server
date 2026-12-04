---
number: 98
anchor: s3outage
title: An S3 endpoint that is unreachable for a few seconds stops `pull` for good
type: Bug
component_line: pull (collector_context), S3 storage backend
jira: PBS-176
jira_overview: PBS-176
status: open
status_text: Open
priority: Medium
component: operations (collector_context, pull_operation), s3_storage_backend
related: PBS-116
reached: Any `pull` with an S3 storage: a restart of the S3 server, a network blip, a failover
---
### Summary

The README says of `pull`: "Any network-related error (network issues, server down, etc) encountered in this mode does not result in immediate termination of the program. Instead, another reconnection attempt is made." That holds for the MySQL source only. When the S3 endpoint cannot be reached, the next checkpoint upload fails after the AWS SDK's retries, and `pull` exits with code 1. It does not wait and retry. Its replication listener goes down with it, so the replicas lose their source too.

Cause: `collector_context` catches only `easymysql::core_error` (`src/operations/collector_context.cpp:226`, `:277`) and reconnects. The S3 backend throws `std::system_error` ("cannot put object into S3 bucket"), which reaches the operation thread in `pull_operation.cpp` and ends the process.

### Steps to reproduce

1. Run `pull` with an S3 storage (versitygw 1.8.0 here, `checkpoint_interval` 1 s) against a source that writes one row a second.
2. Kill the S3 server, and start it again 30 s later.

Native run on the QA host (debug build): `pull` exited 8 s after the kill: `cannot put object into S3 bucket: <> - socket connection refused. (aws-c-io: AWS_IO_SOCKET_CONNECTION_REFUSED)`. Under the Shadow simulator (`extra/qa/shadow_test.py`, both modes):

- `s3_restart`: the S3 server killed at 40 s and started again at 60 s. `pull` exits at 54.7 s (`AWS_IO_SOCKET_TIMEOUT`).
- `s3_pause`: the link to the S3 server goes silent from 40 to 100 s (connections stay open, nothing arrives). `pull` exits at 77 s ("Http connection channel shut down due to failure to meet throughput minimum").

In both cases the storage stays a valid prefix of the source. Nothing is lost if something restarts `pull`, but nothing tells the operator to.

### Impact

A routine event on the storage side, such as a MinIO or versitygw restart, a load balancer failover or a short network partition, stops binlog collection until someone restarts the service. If the source purges its binlogs in the meantime, the data is gone. The same outage on the MySQL side is survived, so operators who read the README expect the same here.

### Expected behaviour

Treat a storage error that comes from the network (connection refused, timeout, reset, a 5xx answer after the SDK's retries) like a lost source connection: log it, keep the data not yet uploaded in the buffer, wait `idle_time`, and try again. Exit only on errors that retrying cannot fix (access denied, no such bucket, a full local buffer directory). Alternatively, document that `pull` with S3 storage must run under a supervisor that restarts it, and say so in the log line.

### Tests

`extra/qa/shadow_test.py`, cases `s3_restart` and `s3_pause` (Wednesdays and Sundays in the nightly), known failures of this ticket. Under the same simulation `s3_lossy` (2 % packet loss and 20 ms latency to the S3 server) and the S3 kill sets pass: the SDK's retries cover lost packets, not an outage.

@verified Reproduced natively and under Shadow on 2026-11-25 with the nightly's debug build of 2026-11-24.
