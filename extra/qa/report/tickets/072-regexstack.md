---
number: 72
anchor: regexstack
title: A `SET` statement followed by 100,000 spaces from a logged-in client crashes `pull` with a segmentation fault (`std::regex` stack overflow)
type: Bug
component_line: crash · minimysql (network_service, handshake_query_patterns)
jira: PBS-140
jira_overview: PBS-140
status: fixed
status_text: Fixed upstream
article_status: Fixed upstream in `a95936c` and `dd29e75` (PBS-140)
priority: High
component: minimysql (network_service, handshake_query_patterns)
related: PBS-103, PBS-135
reached: Any client of `pull` with the replica credentials, one COM_QUERY packet
---
**Update (2026-11-30): fixed upstream.** Upstream `a95936c` and `dd29e75` (PBS-140) compile the handshake patterns with Boost.Regex, which keeps its backtracking state on the heap, and treat a `boost::regex_error` (Boost's own complexity limit) as "not a handshake statement". Re-checked on `pbt-init` @ `075039d` (debug build, MySQL 8.4.8, position mode): `listener_login_test` `long_statement` sends `SET` with 1,000 to 1,000,000 spaces and every one gets an error while `pull` stays up; the nine long-run cases of `listener_command_fuzz_test` pass. Their known-failure entries are removed (`f9dfeb6`), and `listener_packet_fuzzer` now matches with Boost.Regex too (2 min, no sanitizer report). The TLS variants run in the nightly.

### Summary

The listener passes the statement of a COM_QUERY, which can be almost 16 MiB long, to `std::regex_search` for each handshake pattern (`network_service.cpp:1045-1050`). The patterns contain `\s+`, `\s*` and `[0-9]+` (`handshake_query_patterns.hpp`). The regex executor of libstdc++ recurses once per matched character, so a statement such as `SET` followed by 100,000 spaces overflows the stack. The listener runs on the process's main `io_context`, so the whole `pull` process dies with a segmentation fault, collector included. No length limit is applied before the match.

### Reproduction

1. Start `pull` and log in with the listener's user and password.
2. Send COM_QUERY with `SET` followed by 1,000 spaces, then 20,000: each is answered with a syntax error, and `pull` keeps running.
3. Send `SET` followed by 100,000 spaces (a 100 KB packet): the connection closes without a reply and `pull` has exited on SIGSEGV. Its log ends with `parsed client command`; nothing is flushed or reported.

The same with the debug and the release build (default 8 MiB stack). The long run of digits after `SET @master_heartbeat_period=` was not reached, as the first variant already ends the process.

### Impact

- One packet from any client that can log in (or from anyone holding the replica credentials, see PBS-134 and PBS-139) stops the Binlog Server, as in PBS-112 before its fix: the backup stops and every replica is disconnected.

### Expected behaviour

A statement of any length the protocol allows is refused or answered, and `pull` keeps running.

### Suggested fix

- Refuse statements longer than a few KiB before matching: no handshake statement is longer.
- Or replace the regular expressions with hand-written prefix parsing, which would also settle what is left of PBS-103.

### Update (2026-11-16): other statements, and the sanitizers

- The limit lies between 20,000 and 40,000 characters: `SET @master_heartbeat_period=` followed by 20,000 digits is answered, 40,000 digits end `pull`, with the debug, ASan and release builds.
- Eight more statements with a run of 100,000 characters end `pull` the same way, on every build: tabs before `NAMES`, spaces before or after the `=` of a heartbeat period, digits after it, line feeds before `@slave_uuid`, spaces before `@replica_uuid`, and `SET` with a run of carriage returns that matches no pattern. A long text after a matched prefix, and long runs in statements that do not start with `SET`, are answered.
- With the ASan build the report is `AddressSanitizer: stack-overflow … std::__detail::_Executor<…>::_M_dfs (regex_executor.tcc)`, on the main thread: stack exhaustion, not heap corruption. With a ThreadSanitizer build `pull` already fails at 20,000 spaces, and it does not exit: it stays up and serves nobody.
- No other input of the new command test ended `pull`: malformed bodies of every command, every command byte, and 300 random connections after a login (1,500 in three more runs) all leave it running, with no sanitizer report.

### Tests

`extra/qa/listener_login_test.py`, case `long_statement` (added in `7746110`; Sundays in the nightly, debug build), listed in `extra/qa/nightly/qa_known_failures.txt`. Not added: a property in `tests/replication_source_property_test.cpp`. Since `732410b`: `extra/qa/listener_command_fuzz_test.py`, cases `regex_run_threshold` and eight `regex_run_*` (Wednesdays in the nightly), known failures of this ticket; they run last, as each ends `pull`.

@verified Verified on Linux (Ubuntu 24.04, GCC 14, libstdc++; the nightly's debug and release builds of 2026-11-15, `pbt-init` @ `384d200` changes no product code after them, upstream main @ `2b18690`) with MySQL 8.4.8, 2026-11-16. Builds with libc++ (the clang presets) were not tested.
