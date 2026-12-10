---
number: 74
anchor: hugestatement
title: One 16 MB statement from a logged-in client keeps every client of the replication source waiting for seconds
type: Bug
component_line: security · minimysql (network_service, session_frame_stream)
jira: PBS-156
jira_overview: PBS-156
status: open
status_text: Open
priority: Medium
component: minimysql (network_service, session_frame_stream, handshake_query_patterns)
related: PBS-140, PBS-135
reached: Any client of `pull` with the replica credentials, one COM_QUERY packet
---
### Summary

The listener searches a COM_QUERY statement with four regular expressions (`network_service.cpp:1046-1050`), each tried from every character of the statement, on the one thread that serves all sessions. Nothing limits the statement: the frame reader's limit is 16 MiB (`session_frame_stream_fwd.hpp:28`), which a 3-byte length can never reach, so the check at `session_frame_stream.cpp:207` never fires. A statement of 16,777,214 bytes that matches nothing is answered with a syntax error only after the four searches, and no other client is served meanwhile.

### Reproduction

1. Log in to `pull` and send one COM_QUERY frame of 0xFFFFFF bytes (16,777,214 times `x`).
2. The answer, `ERR 1064 Syntax error`, comes after 25 to 26 s with the debug build, 132 s with the ASan build and 3.2 s with the release build. A second client that tries to log in meanwhile waits the same time.
3. No crash and no memory growth. Statements of 1 MB delay other logins in proportion.

Since PBS-140 replaced std::regex with Boost.Regex (upstream `dd29e75`), the `x` statement is answered after about 2 s with the debug build and 0.6 s with the release build. The stall is still there, and depends on the text: a statement of `SET \n` lines, on which `^` matches at every line, keeps other clients waiting 12.7 s with the debug build and 2.6 s with the release build. Lines of `SET @source_heartbeat_period \n` take 4.6 s and 0.6 s (2026-12-10, both builds of that night's nightly, position mode).

The empty frame that must follow a frame of exactly 0xFFFFFF bytes is not read as its continuation: the session is closed on it.

### Impact

- One logged-in client (or anyone holding the replica credentials, PBS-134 and PBS-139) that repeats such statements keeps the replication source from serving its replicas: about 3 s of stall for every 16 MB sent to a release build. Repeating them from one client was not run.
- This is the same code as PBS-140 with a different effect (a stall instead of a crash); a limit on the statement length closes both.

### Expected behaviour

A statement longer than any handshake statement is refused at once, without being searched.

### Suggested fix

- Refuse COM_QUERY statements longer than a few KiB before matching (PBS-140's fix).
- Set the frame reader's limit to what the listener needs for each command, and handle the continuation frame of a 0xFFFFFF payload.

### Tests

`extra/qa/listener_command_fuzz_test.py`, case `query_max_frame` (added in `732410b`; Wednesdays in the nightly, debug build), listed in `extra/qa/nightly/qa_known_failures.txt`. It fails when another client waits more than 10 s. With std::regex it failed with the debug and ASan builds and passed with the release build (3.2 s). Since the switch to Boost.Regex it passes with the debug build too ("KNOWN PASSED" in the nightly of 2026-12-09, 1.8 s).

Cases `query_max_frame_set_lines` and `query_max_frame_heartbeat_lines` (added 2026-12-10) send the same frame as lines that begin like a handshake statement. `query_max_frame_set_lines` still fails with the debug build (12.7 s) and is listed as a known failure. None of the three statements makes Boost.Regex give up, so the `handshake query matching aborted` warning that PBS-140 added is not logged; no input tried has reached it (see `extra/qa/COVERAGE_GAPS.md`, 2026-12-10).

@verified Re-measured on 2026-12-10 with Boost.Regex (the debug and release builds of the nightly of 2026-12-10, `pbt-init` @ `c87e12e`, `src/` as in `753a385`). Verified on Linux (Ubuntu 24.04, GCC 14, the nightly's debug build of 2026-11-15, `pbt-init` @ `732410b`, upstream main @ `2b18690`) with MySQL 8.4.8, 2026-11-16; also the ASan and release builds of the same night, in position and GTID mode. That every pattern is tried at every character is from the code, not profiled.
