---
number: 22
anchor: rawmode
title: `mysqlbinlog --raw` cannot copy binlogs from the replication source
type: Bug
component_line: minimysql / operations (replication source)
jira: PBS-86
jira_overview: PBS-86
status: fixed
status_text: Fixed upstream
article_status: Fixed upstream in `a338dde` (PBS-42 part 5)
priority: Medium
component: operations (sender_context), minimysql (network_service)
reached: Binlog backups with `mysqlbinlog --read-from-remote-server --raw` from `pull`
---
### Summary

A MySQL source starts every binlog it sends with an artificial ROTATE event that names the binlog and position. The storage does not keep artificial events, and the replication source sends the stored events as they are (`sender_context::get_event()`), so a client never learns the name of the binlog it is reading. `mysqlbinlog --raw` names its output files from that event and fails:

```
mysqlbinlog: Can't create/write to file '' (OS errno 2 - No such file or directory)
ERROR: Could not create log file ''
```

### Reproduction

`mysqlbinlog --read-from-remote-server --raw --to-last-log --result-file=<dir>/ binlog.000001` with two binlogs:

- against the MySQL source: exit 0, `binlog.000001` and `binlog.000002` written, both identical to the source's files;
- against `pull`: exit 1 with the error above, no files.

### Impact

- Raw binlog backups with `mysqlbinlog --raw` (usually with `--stop-never`), the common way to copy binlogs with `mysqlbinlog`, do not work against `pull`.
- Replicas also rely on the artificial ROTATE events to track the source binlog name and position (see PBS-120).
- It hides PBS-80's effect on clients: with the closing ROTATE of a binlog missing from the storage, a raw-mode client could not tell where one binlog ends and the next begins; this can only be checked once raw mode works.

### Expected behaviour

The replication source sends an artificial ROTATE event (timestamp 0, `LOG_EVENT_ARTIFICIAL_F`, next position 0) naming the binlog and start position at the start of the stream and whenever it moves to the next stored binlog, as a MySQL source does, and `mysqlbinlog --raw` writes copies identical to the stored binlogs.

### Suggested fix

Generate the artificial ROTATE in the sender when it starts a binlog (`operations/event_generation_helpers.cpp` already has `generate_rotate_event()`, used by the collector in rewrite mode), and send the FORMAT_DESCRIPTION event first when the requested position is past it, as a MySQL source does.

### Resolution

Fixed upstream in `a338dde` ("PBS-42 feature: Implement basic support for COM_BINLOG_DUMP packet handling (part 5)"): `sender_context` now sends an artificial ROTATE event naming the binlog at the start of the stream and at every switch to the next binlog, and an artificial FORMAT_DESCRIPTION event when resuming from a position.

### Tests

- MTR: `binlog_streaming.rs_raw_mode` copies the binlogs from `pull` with `mysqlbinlog --raw --to-last-log` and compares the closed first binlog with the server's. It fails on MySQL 8.0.45 and 8.4.8 against `pull`; the same command against the MySQL server itself passes on both.

@verified Verified on Linux (Ubuntu 24.04, GCC 14, debug build) with `mysqlbinlog` from MySQL 8.4.8 against `pull` and against the MySQL source, and with the MTR test on 8.0.45 and 8.4.8, on upstream main @ `ee82afa`. Fix confirmed on upstream main @ `fd8a2d5`: `rs_raw_mode` passes on MySQL 8.0.45 and 8.4.8.
