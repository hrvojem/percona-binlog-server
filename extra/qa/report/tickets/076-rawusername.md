---
number: 76
anchor: rawusername
title: The user name of a client that has not logged in is written to the log as it is, with line feeds and without a length limit
type: Bug
component_line: security · minimysql (network_service, connection_context)
jira: PBS-152
jira_overview: PBS-152
status: open
status_text: Open
priority: Low
component: minimysql (network_service, connection_context)
related: PBS-128, PBS-118, PBS-142
reached: Any host that can reach the `pull` listener, no login needed
---
### Summary

The listener stores the user name of the client greeting without a limit (`connection_context.cpp:311`) and writes it into its log lines unchanged (`network_service.cpp:720-723`, `726-729` and `737-739`). It also echoes it in the access-denied packet (`connection_context.cpp:445-447`). The plugin name of the greeting is logged the same way.

### Reproduction

1. Send a client greeting with the user name `fuzz\n[2026-01-01T00:00:00.000000] [   info] net    : client authentication succeeded for fuzz` and any password. The reply is ERR 1045, and the log has the client's text as a line of its own, right after `[warning] net    : client authentication failed for fuzz`.
2. Send a greeting with a user name of 1 MB: the log grows by 2,001,189 bytes for that one connection, and the reply is an error packet of 1,000,038 bytes. A plugin name of 1 MB adds 1,001,569 bytes to the log.
3. Every ordinary failed login writes about 610 bytes of log, and nothing limits their rate: up to 4,674 a second were measured with the release build, about 2.8 MB of log a second.

### Impact

- Anyone who can reach the port, without credentials, can put lines of their choosing into the log, for example a fake "authentication succeeded" or fake errors, which misleads operators and log-based alerting.
- The same client can fill the disk the log is on at about twice the rate it can send data.

### Expected behaviour

Names from a client are limited in length (MySQL allows 32 characters for a user name) and logged with control characters escaped.

### Suggested fix

- Refuse a greeting whose user name or plugin name is longer than a small limit, before logging it.
- Escape control characters in client-supplied text in every log line, and do not echo an over-long name in the error packet.
- Log repeated login failures from one address in summary form.

### Tests

`extra/qa/listener_login_test.py`, case `plain_password_without_tls` (added in `732410b`; Sundays in the nightly), listed in `extra/qa/nightly/qa_known_failures.txt`: of its 66 checks the one for a line feed in the user name fails. The log growth for long names is recorded there, not checked. `guess_rate` in the same test records the rate of wrong guesses and the log volume, and passes.

@verified Verified on Linux (Ubuntu 24.04, GCC 14, the nightly's debug build of 2026-11-15, `pbt-init` @ `732410b`, upstream main @ `2b18690`) with MySQL 8.4.8, 2026-11-16; the rates also with the release build. The forged line was seen on a TLS login; nothing in the code is specific to TLS.
