---
number: 55
anchor: listeneremfile
title: Running out of file descriptors ends the replication source's accept loop for good: `pull` stays up but stops listening
type: Bug
component_line: security · minimysql (network_service)
jira: PBS-128
jira_overview: PBS-128
status: open
status_text: Open
priority: Medium
component: minimysql (network_service)
reached: A `pull` listener reachable by clients that can open many connections (no login needed), every mode
---
### Summary

The listener accepts every TCP connection, with no limit on how many, and a client that never logs in holds its socket until `read_timeout`. Once the process runs out of file descriptors, `async_accept` fails with EMFILE. `network_service`'s accept loop (`network_service.cpp` around line 1186) treats every accept error other than `operation_aborted` or `bad_descriptor` as fatal, throws, and `handle_exception("listener")` ends the loop. `pull` keeps running, still collecting from the source, but never accepts another connection, even after the clients have gone.

### Reproduction

1. Run `extra/qa/listener_exhaustion_test.py`. It starts `pull` with RLIMIT_NOFILE lowered to 256, opens 456 idle TCP connections to the listener, closes them all, and then tries a clean `mysqlbinlog` dump.
2. `binsrv.log`: `[error] net : system error caught in listener: system:24 Too many open files`. After the flood `pull` is back to 12 descriptors and alive, but no dump succeeds within 24 s (and none ever does).
3. With the default soft limit of 1024 (Ubuntu 24.04), about 1,200 connections are enough. They need no credentials.

### Impact

- Anyone who can reach the listener port can permanently stop it from serving replicas and point-in-time recovery, until `pull` is restarted. Because the process stays up, a supervisor will not restart it.
- A legitimate burst can do the same (many replicas reconnecting at once against a low limit).

### Expected behaviour

Running out of descriptors is temporary. The listener refuses or delays new connections while it lasts and accepts again once descriptors are free.

### Suggested fix

- On EMFILE / ENFILE / ENOBUFS / ENOMEM / ECONNABORTED, log, wait briefly (for example 100 ms with back-off) and continue the loop instead of throwing.
- Add a configurable maximum number of concurrent sessions (and per address), and a shorter timeout for sessions that have not logged in yet.
- If the accept loop ever does end on an error, end the process too, so that a supervisor restarts it.

### Tests

`extra/qa/listener_exhaustion_test.py` case `idle_flood`. Its other cases pass: frame headers announcing almost 16 MB on 150 connections grew memory by 2.4 MB (nothing is allocated ahead of the data), and a payload fed one byte a second is closed at exactly `read_timeout`.

@verified Verified on Linux (Ubuntu 24.04, GCC 14, debug build) on `pbt-init` @ `23ef45c` (upstream main @ `2b18690`), 2026-11-16.
