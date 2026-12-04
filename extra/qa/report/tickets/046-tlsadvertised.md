---
number: 46
anchor: tlsadvertised
title: With an `ssl` section the `pull` listener advertises TLS but cannot complete a TLS handshake
type: Bug
component_line: minimysql (network_service, connection_context)
jira: PBS-119
jira_overview: PBS-119
status: fixed
status_text: Fixed upstream
article_status: Fixed upstream in `6b0960f` (PBS-31 part 3, #224)
priority: High
priority_note: (if PBS-31 part 1 is released without part 2)
component: minimysql (network_service, connection_context)
reached: Any client of `pull` with the default `--ssl-mode` (PREFERRED), REQUIRED or VERIFY_*, and replicas with `SOURCE_SSL=1` (the 9.x default), once the documented `ssl` section is configured
field_order: Status|Priority|Component|Introduced in|Jira
field.Introduced in: `d50b523` (PBS-31 part 1)
field.Jira: PBS-119
---
### Summary

PBS-31 part 1 adds `replication_source.ssl` (`cert`, `key`) and `require_secure_transport`, and documents them in the README. When the `ssl` section is present, `network_service` loads the certificate and key, and `connection_context::get_default_server_capabilities()` sets `CLIENT_SSL` in the server greeting. But the session never upgrades the connection: there is no handling of the client's SSL request and no TLS handshake. A client that sees `CLIENT_SSL` and wants TLS sends the SSL request followed by a TLS ClientHello; the listener answers with plain MySQL protocol, and the client fails with `SSL connection error: error:0A00010B:SSL routines::wrong version number`.

`require_secure_transport` is checked only when the configuration is loaded (an `ssl` section must be present), and is not enforced: a client with `--ssl-mode=DISABLED` is accepted and served.

### Reproduction

1. Configure `pull` with `"ssl": {"cert": ".../std_data/rs_cert.pem", "key": ".../std_data/rs_priv.pem"}` (the MTR suite's test certificate).
2. Run `mysqlbinlog --read-from-remote-server --raw ... binlog.000001` without any `--ssl-mode` (the default, PREFERRED): it fails with the error above. `--ssl-mode=REQUIRED` and `VERIFY_CA` fail the same way, as does a MySQL replica with `SOURCE_SSL=1` (Last_IO_Error 2026).
3. With `"require_secure_transport": true`, `mysqlbinlog --ssl-mode=DISABLED` connects and copies everything.

### Impact

- Following the README and adding the `ssl` section breaks every client that keeps its default TLS setting: the `mysql` client, `mysqlbinlog`, the connectors (PREFERRED) and MySQL 9.x replicas (which require SSL by default). Without the section, the same clients would fall back to a plain connection.
- `require_secure_transport` gives a false sense of security: plain connections are still served.

### Expected behaviour

Either the TLS handshake (PBS-31 part 2) lands together with this configuration, or, until it does, the listener does not set `CLIENT_SSL` (PREFERRED clients then fall back to plain, REQUIRED ones get a clear "SSL is required but the server doesn't support it") and refuses to start with `require_secure_transport`. With TLS working, a plain client under `require_secure_transport` should get ER_SECURE_TRANSPORT_REQUIRED (3159), as from MySQL.

### Tests

`extra/qa/pull_tls_test.py` (13 cases, every night): plain clients with and without the `ssl` section and the four startup checks (missing certificate, missing key, mismatched key, non-PEM certificate: each makes `pull` exit at once with a precise message) pass; the seven TLS cases fail as described and are known failures of this ticket.

### Fix check (2026-11-02)

PBS-31 part 2 (`b6774c7`) moved the listener onto `session_frame_stream` over an upgradable socket, and part 3 (`6b0960f`) performs the TLS handshake when the client greeting asks for it, then reads the real greeting over TLS; in a TLS session the password arrives in plain and is checked by `check_client_full_authentication_plain()`. On `pbt-init` @ `110a027`, six of the seven failing `pull_tls_test` cases pass: `mysqlbinlog` with `--ssl-mode` PREFERRED, REQUIRED and VERIFY_CA copies every closed binlog exactly, a TLS client needs no RSA key, a TLS client is accepted under `require_secure_transport`, and a MySQL 8.4.8 replica with `SOURCE_SSL=1` ends with the source's data. A plain client under `require_secure_transport` is now refused, but without an error packet: [[48]]. The upstream MTR test `rs_authentication` (six `--ssl-mode` combinations) passes on 8.4.8 and 9.7.2.

@verified Verified on Linux (Ubuntu 24.04, GCC 14, debug build) with `mysqlbinlog` and a replica of MySQL 8.4.8, on `pbt-init` @ `4624f05` (upstream main @ `d50b523`).
