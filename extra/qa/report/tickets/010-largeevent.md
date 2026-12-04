---
number: 10
anchor: largeevent
title: Binlog events of 16 MB or more cannot be sent to replicas in pull mode
short_title: Binlog events of 16 MB or more cannot be sent to replicas
type: Bug
component_line: minimysql (replication source)
jira: PBS-76
jira_overview: PBS-76
status: open
status_text: Open
priority: High
component: minimysql (connection_context, network_io_operations)
reached: Any replica dumping a binlog through `pull` mode that contains an event of 16,777,211 bytes or more
field_order: Status|Priority|Component|Jira
field.Jira: PBS-76
---
### Summary

The MySQL protocol limits a packet payload to 0xFFFFFF (16,777,215) bytes: larger payloads are split into several packets, and a payload whose length is an exact multiple of 0xFFFFFF is followed by an empty packet. The replication source listener does neither:

1. `minimysql::connection_context::generate_encoded_binlog_event()` always writes one packet with a 3-byte length of `event size + 1` (the extra byte is the OK marker), so the length wraps around past 0xFFFFFF and no closing empty packet is sent;
2. `minimysql::async_write_mysql_frame()` rejects any buffer of 16 MiB or more (`frame payload size too large to send`), so the session ends before such an event is sent.

### What the encoder produces

- event of 16,777,213 bytes: one packet, correct;
- event of 16,777,214 bytes: one packet of 0xFFFFFF bytes and no closing empty packet, so a client waits for a packet that never comes;
- event of 16,777,215 bytes: the header length is `0`;
- event of 16,777,216 bytes: the header length is `1`;
- event of 20,000,000 bytes: the header length is `3,222,785`, and the rest of the event is read as further packets.

### Impact

In `pull` mode, once a replica reaches a binlog event of about 16 MB or more (16,777,211 bytes, where the frame including its header reaches 16 MiB), the write is rejected and the session ends (confirmed end to end, see below). The replica reconnects, asks for the same position and fails again, so replication stops permanently at that event. MySQL allows events up to 1 GB (`max_allowed_packet`); a single row with a large `LONGBLOB`, `LONGTEXT` or `JSON` value produces such an event. The existing MTR test `rs_large_event` uses a 1.5 MB event, below the limit.

### Expected behaviour

Events of any size up to the MySQL limit are sent as the MySQL server sends them: split into packets of at most 0xFFFFFF bytes with consecutive sequence numbers, followed by an empty packet when the payload length is an exact multiple of 0xFFFFFF.

### Suggested fix

- Split the payload in `generate_encoded_binlog_event()` (or in a shared helper used for all server packets) into packets of at most 0xFFFFFF bytes, adding the closing empty packet when needed.
- Let `async_write_mysql_frame()` send such multi-packet buffers instead of rejecting buffers of 16 MiB or more (limit by the configured maximum event size instead).

### Tests

- `tests/minimysql_property_test.cpp`: `MinimysqlBinlogEventFramesRoundTrip` encodes events of generated sizes (small, around 0xFFFFFF, and up to two packets) and reassembles them as a MySQL client does. It fails in every run today, shrinking to an event of 16,777,214 bytes.
- MTR: `binlog_streaming.rs_huge_event`, a copy of upstream's `rs_large_event` with a 20 MB `LONGBLOB` value instead of 1.5 MB, dumps the binlog through `pull` with `mysqlbinlog --read-from-remote-server`, replays the dump and compares the row. It fails today and should pass after the fix.

### End-to-end result

With `rs_huge_event` on MySQL 8.0.45 and 8.4.8 (upstream's 1.5 MB `rs_large_event` passes on both as a control), `mysqlbinlog` stops at the large row event with:

```
ERROR: Got error reading packet from server: Lost connection to MySQL server during query
WARNING: The range of printed events ends with a row event or a table map event that does not have the STMT_END_F flag set. ...
```

The dump ends after about 4.4 KB, before the 20 MB row, and the Binlog Server utility logs for that session:

```
[error] net    : system error caught in session 127.0.0.1:35838: system:90
  frame payload size too large to send: Message too long [system:90]
```

@verified Verified on Linux (Ubuntu 24.04, GCC 14) with the property test, a standalone program printing the encoded headers, and end to end with the MTR test `rs_huge_event` on MySQL 8.0.45 and 8.4.8. Open on upstream main @ `ee82afa`.
