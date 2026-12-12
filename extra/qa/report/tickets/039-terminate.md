---
number: 39
anchor: terminate
title: A dump from a position inside an event terminates the whole `pull` process
type: Bug
component_line: crash · binsrv (indexed_event_block), replication source
jira: PBS-112, PBS-200
jira_overview: PBS-112
status: partly
status_text: Partly fixed (PBS-112)
article_status: Open; the crash fixed upstream in `dd136e5` (PBS-112, #232)
priority: High
component: binsrv (indexed_event_block), operations (sender_single_file_context)
related: PBS-73
reached: Any COM_BINLOG_DUMP to `pull` whose position is not at an event boundary (a mistyped or foreign position), or a corrupted stored binlog
field_order: Status|Priority|Component|Jira|Introduced in|Related
field.Jira: PBS-112, PBS-200
field.Introduced in: `c31c880` (PBS-29 part 1)
---
### Summary

`indexed_event_block::extract_event_size_internal()` (`indexed_event_block.cpp`) is declared `noexcept`, but it builds a `events::common_header_view` over the bytes at the given offset, and that constructor throws `std::logic_error` (`invalid event code in event header`) when the type code byte is not a known event type. An exception leaving a `noexcept` function calls `std::terminate`. The function is reached from `get_first_event_size_in_unparsed_tail()` (also `noexcept`), which `sender_single_file_context` calls for the preamble and for every block whose first event does not fit, and from the `indexed_event_block` constructor.

So any block whose unparsed part starts with bytes that are not an event header ends the process instead of failing the one session. The listener catches exceptions per session (`handle_exception("session ...")`), but `std::terminate` bypasses that: the collector stops too.

### Reproduction

1. Start `pull` on a storage with a binlog that holds a few transactions.
2. `mysqlbinlog --read-from-remote-server --start-position=<position after a transaction + 5> binlog.000001` against `pull`.
3. `mysqlbinlog` fails, and the `pull` process is gone (`kill -0` fails). Its log ends with the session's socket error; the `terminate called after throwing ... invalid event code in event header` message goes to stderr.

### Impact

- One COM_BINLOG_DUMP with a position that is not an event boundary, from any client that can authenticate (a mistyped `--start-position`, a position taken from another server, a buggy replica), stops the Binlog Server: the backup stops and every replica is disconnected.
- A corrupted stored binlog has the same effect for any reader that reaches the damaged bytes.
- Before PBS-29 the same input made a debug build abort on an assertion and a release build loop or stream garbage (PBS-73); now it terminates in every build.

### Expected behaviour

The session fails cleanly: the client gets an error (MySQL answers ER 1236 for a position that is not an event boundary), the listener and the collector keep running.

### Suggested fix

- Drop `noexcept` from `extract_event_size_internal()` and `get_first_event_size_in_unparsed_tail()`, or read the event size field directly without constructing a validating `common_header_view` there, and let the callers treat an invalid header as corruption (an exception the session handler already catches).
- Optionally, validate the requested position against the event boundaries before streaming and reply with ER 1236.

### Tests

- `tests/sender_context_property_test.cpp`: `MisalignedDumpPositionNeverStreamsGarbage` (a dump from a position inside a stored event) aborts the test process: `terminate called after throwing an instance of 'util::mixin_exception_adapter<std::logic_error, std::source_location>' what(): invalid event code in event header`.
- `tests/indexed_event_block_property_test.cpp`: `IndexedEventBlockIndexesOnlyCompleteEvents` (arbitrary bytes, which must be indexed consistently or rejected with an exception) aborts the same way.
- MTR: `binlog_streaming.rs_misaligned_dump_position` dumps with `mysqlbinlog --start-position` 5 bytes past a transaction boundary, then requires `pull` to still run and to serve a dump from an event boundary. It fails on MySQL 8.0.45, 8.4.8 and 9.7.2: `The Binlog Server Utility terminated after a dump from a misaligned position`.
- `tests/replication_source_property_test.cpp`: `ReplicationSourceSurvivesAnyDumpPosition` dumps from a generated binlog name and position, then requires a new connection to log in and get OK to `COM_PING`. It aborts the test process with the same `std::terminate`.
- The first suggested fix was tried on the QA host (only `noexcept` dropped from `extract_event_size_internal()` and `get_first_event_size_in_unparsed_tail()`, not committed): the MTR test passes on all three versions and the property passes; without it both fail.

### Update (2026-10-29): a second trigger in GTID mode

Since PBS-29 part 2 (`7cd6e24`) a GTID dump (`COM_BINLOG_DUMP_GTID`) reaches the same `noexcept` path from a different side. A transaction the replica already has is skipped by its `transaction_length`; when that length is too long (a damaged stored GTID event), the sender lands inside the next transaction's GTID event and reads those bytes as an event header. With an invalid type code there, the exception escapes `indexed_event_block::extract_event_size_internal` (`noexcept`) and the process terminates. An overrun of 5 bytes into an untagged GTID_LOG is enough. A replica that already has the damaged transaction thus brings `pull` down for every client. The same fix applies; in addition, a transaction length that does not end on an event boundary could be rejected before skipping.

Tests: `GtidModeRejectsDamagedTransactionsCleanly` (property, `sender_context_property_test`) found it; `GtidModeSkipsATooLongTransactionWithoutTerminating` reproduces it deterministically (overruns of 1-64 bytes into untagged, tagged and anonymous transactions). Both are known failures of PBS-112 in the nightly.

### Update (2026-11-12): the crash is fixed by PBS-112

Upstream `dd136e5` ("PBS-68 PBS-112 bug: Remove noexcept from functions that may throw on malformed event data", #232) removed `noexcept` from `indexed_event_block::extract_event_size_internal()`, the first suggested fix. A dump from a position inside an event now fails only its own session, and `pull` keeps running. On `pbt-init` @ `110a392` and in the nightlies of 2026-11-09 to 2026-11-11, `rs_misaligned_dump_position` passes on MySQL 8.0.45, 8.4.8 and 9.7.2, and `ReplicationSourceSurvivesAnyDumpPosition`, `IndexedEventBlockIndexesOnlyCompleteEvents`, `GtidModeRejectsDamagedTransactionsCleanly` and `GtidModeSkipsATooLongTransactionWithoutTerminating` pass in the debug, ASan and release builds.

Still open: the dump is not refused. When the bytes at the requested position happen to form a valid-looking event header, they are streamed as an event; from position 20, 16 bytes into the FORMAT_DESCRIPTION, the client receives bytes from inside that event as an event of its own. MySQL refuses such a position with ER 1236. `MisalignedDumpPositionNeverStreamsGarbage` still fails in every build (a known failure in the nightly). The second suggested fix, checking the requested position against the event boundaries before streaming, would close it.

### Update (2026-12-12): the missing ER 1236 filed as PBS-200

PBS-200 (filed 2026-12-10) reports the open part above together with dumps from a position past the end of a binlog: in both cases `pull` closes the connection where MySQL answers ER 1236, so a MySQL replica keeps reconnecting instead of stopping with an error. The nightly has caught both since Tomislav's PBT-037 was ported: `listener_command_fuzz_test` cases `binlog_dump_error_past_end` and `binlog_dump_error_inside_event` (plain and TLS) and `listener_differential_test` `binlog_dump_errors*` are known failures, now listed under PBS-200.

@verified Verified on Linux (Ubuntu 24.04, GCC 14, debug build) after merging upstream main @ `c31c880`, with both property tests and end to end with `mysqlbinlog` 8.4.8 against `pull`. Confirmed in the release build (`release_gcc14`, with `NDEBUG`) by the nightly of 2026-10-27 on `pbt-init` @ `66b3d30`: `MisalignedDumpPositionNeverStreamsGarbage`, `IndexedEventBlockIndexesOnlyCompleteEvents` and `ReplicationSourceSurvivesAnyDumpPosition` abort with the same `terminate called … invalid event code in event header` (SIGABRT). Before `c31c880`, the release build streamed a cut event or ran out of memory instead (PBS-73).
