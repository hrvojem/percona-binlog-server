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

`extra/qa/listener_command_fuzz_test.py`, case `query_max_frame` (added in `732410b`; Wednesdays in the nightly, debug build), listed in `extra/qa/nightly/qa_known_failures.txt`. It fails when another client waits more than 10 s, so it fails with the debug and ASan builds and passes with the release build, where the stall is 3.2 s.

@verified Verified on Linux (Ubuntu 24.04, GCC 14, the nightly's debug build of 2026-11-15, `pbt-init` @ `732410b`, upstream main @ `2b18690`) with MySQL 8.4.8, 2026-11-16; also the ASan and release builds of the same night, in position and GTID mode. That every pattern is tried at every character is from the code, not profiled.
