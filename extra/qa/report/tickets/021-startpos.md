---
number: 21
anchor: startpos
title: The replication source ignores the requested binlog and position and always streams from the first binlog
type: Bug
component_line: minimysql / operations (replication source)
status: fixed
status_text: Fixed upstream
article_status: Fixed upstream in `a338dde` (PBS-42 part 5)
priority: High
component: minimysql (network_service), operations (sender_context)
reached: Any client of `pull` that starts after the first stored binlog, e.g. `mysqlbinlog` for point-in-time recovery
---
### Summary

`COM_BINLOG_DUMP` carries the binlog file and position the client wants to start from. The listener parses them (`connection_context.cpp:429-430`) but does not use them: `handle_binlog_dump_command()` creates its `sender_context` without them (`network_service.cpp:298`: `// TODO: initialize sender_context with binlog_name:position extracted from the COM_BINLOG_DUMP command.`), and the sender always starts at the first stored binlog. The client receives every stored event, labelled as if streaming had started where it asked.

### Reproduction

Two batches of rows in `binlog.000001`, a rotation, a third batch in `binlog.000002`, then `mysqlbinlog --read-from-remote-server --base64-output=decode-rows -v`:

- asking a MySQL source for `binlog.000002`: only the third batch;
- asking `pull` for `binlog.000002`: all three batches;
- asking `pull` for `binlog.000001` with `--start-position` after the first batch: all three batches, the first one printed as `# at <requested position>`.

### Impact

- Point-in-time recovery with `mysqlbinlog --start-position` or from a later binlog against `pull` replays transactions that were already applied, without any error.
- Any client that reconnects and resumes (a replica, once PBS-120 is fixed, or `mysqlbinlog --stop-never` after a disconnect) gets everything again from the start.

### Expected behaviour

Streaming starts at the requested binlog file and position; a request for a binlog or position that is not stored gets an error (as a MySQL source returns `ER_SOURCE_FATAL_ERROR_READING_BINLOG`).

### Suggested fix

Pass the requested binlog name and position to `sender_context` and start fetching there (the storage can already fetch an event block at a given binlog and range), after checking that the position is at an event boundary.

### Resolution

Fixed upstream in `a338dde` ("PBS-42 feature: Implement basic support for COM_BINLOG_DUMP packet handling (part 5)"), which passes the requested binlog name and position from `handle_binlog_dump_command()` to `sender_context` and implements resuming from a position.

### Tests

- MTR: `binlog_streaming.rs_start_position` dumps from the second binlog and from a position after the first batch, and requires the dumps to contain only the later batches. It fails on MySQL 8.0.45 and 8.4.8 against `pull`; the same commands against the MySQL server itself pass on both.

@verified Verified on Linux (Ubuntu 24.04, GCC 14, debug build) with `mysqlbinlog` from MySQL 8.4.8 against `pull` and against the MySQL source, and with the MTR test on 8.0.45 and 8.4.8, on upstream main @ `ee82afa`. Fix confirmed on upstream main @ `fd8a2d5`: `rs_start_position` passes on MySQL 8.0.45 and 8.4.8.
