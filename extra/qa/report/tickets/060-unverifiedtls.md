---
number: 60
anchor: unverifiedtls
title: By default the connection to the source is not verified: a man in the middle captures the replication password and can rewrite the binlog stream
type: Bug
component_line: security · easymysql (connection), configuration defaults
jira: PBS-134
jira_overview: PBS-134
status: open
status_text: Open
priority: High
component: easymysql (connection), configuration defaults
reached: Every `fetch` / `pull` without `connection.ssl.mode` set to `verify_identity` (the default has no `ssl` section)
---
### Summary

Without an `ssl` section, `connection.ssl.mode` is MySQL's `preferred`: TLS when the server offers it, with no check of who the server is. A man in the middle can therefore terminate TLS with any certificate, or remove TLS from the server greeting, and `fetch` carries on. The client is `libmysqlclient`, so this is MySQL's client semantics, but nothing in PBS warns about it, and for a backup tool the source connection is the trust anchor for all the data it stores.

### Reproduction

1. Run `extra/qa/upstream_tls_test.py`. A test CA signs the source's certificate (SAN 127.0.0.1). A proxy that understands the MySQL TLS upgrade sits between `fetch` and the source, and each case logs in as a new user, so the source performs a `caching_sha2_password` full authentication.
2. No `ssl` section, `preferred` or `required`, against an attacker with a self-signed certificate: `fetch` connects and stores data, and the proxy reads the replication password in clear (full authentication sends it inside the TLS session the attacker terminates).
3. `verify_ca` against a certificate the trusted CA issued for `evil.example`: the same.
4. No `ssl` section, or `preferred`, with CLIENT_SSL removed from the greeting: `fetch` continues without TLS.
5. Correct: `verify_ca` and `verify_identity` refuse the self-signed certificate, `verify_identity` also refuses the other host's certificate, and `required` and both `verify_*` refuse the stripped greeting. An HTTPS S3 endpoint with a self-signed certificate is refused before any request is sent.

### Impact

- Anyone on the network path learns the replication user's password, and so can replicate everything from the real source.
- They can also play the source: feed forged transactions into the backup, or destroy it with the binlog names of PBS-131.

### Expected behaviour

The safe configuration is the obvious one: either a verifying default, or a clear warning at startup when the source connection is not verified.

### Suggested fix

- Log a warning at startup when `connection.ssl.mode` is missing, `preferred` or `required` (and for `verify_ca`, say that the host name is not checked).
- Consider `verify_identity` as the default for new configurations, and document how to set `ca`.
- Fixing PBS-133 (plain-TCP authentication) must not make `preferred` without TLS look acceptable.

### Tests

`extra/qa/upstream_tls_test.py`: 14 cases, all behaving as MySQL's client does. The summary lists the 6 accepted without verification.

@verified Verified on Linux (Ubuntu 24.04, GCC 14, debug build) on `pbt-init` @ `384d200` (upstream main @ `2b18690`) with MySQL 8.4.8, 2026-11-16.
