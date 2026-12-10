---
number: 77
anchor: tlsfloor
title: The replication source's TLS versions and cipher suites are whatever the host's OpenSSL policy allows
type: Improvement
component_line: security · minimysql (network_service)
jira: PBS-153
jira_overview: PBS-153
status: fixed
status_text: Fixed upstream
article_status: Fixed upstream in `25cadfc` (PBS-153)
priority: Medium
component: minimysql (network_service)
related: PBS-119, [[58]]
reached: A `pull` listener with an `ssl` section on a host with a legacy OpenSSL policy
---
### Summary

`network_service` creates its TLS context with `tls_server` and sets no options, no minimum protocol version and no cipher list (`network_service.cpp:1277-1278`; there is no such call anywhere in `src/minimysql`). What the listener accepts is therefore decided by the OpenSSL configuration of the host. MySQL sets its own floor (TLS 1.2) and cipher list whatever the host says.

### Measurements

- Ubuntu 24.04's default policy (OpenSSL 3.0.13): TLS 1.2 and 1.3 are accepted; SSLv3, TLS 1.0 and TLS 1.1 are refused. No NULL, anonymous, export, RC4, DES or 3DES suite is accepted. Thirteen TLS 1.2 suites are, among them four with CBC and SHA-1 and six with static RSA key exchange (no forward secrecy), which MySQL 8.4's default list leaves out. The client's order decides the suite.
- With `OPENSSL_CONF` naming a configuration with `MinProtocol = TLSv1` and `CipherString = DEFAULT:@SECLEVEL=0`, as a legacy host policy has, the same binary accepts TLS 1.0 and TLS 1.1 with four CBC-SHA1 suites each.
- Renegotiation by the client is refused, compression is off, and a client that asks for TLS is never served in plain.

### Impact

On a host with a legacy crypto policy the binlog stream to replicas can be negotiated down to TLS 1.0, where a MySQL source in the same place would refuse. On a default host the weaker TLS 1.2 suites stay available to a client that asks for them.

### Suggested fix

- Set the minimum version to TLS 1.2 on the context (`SSL_CTX_set_min_proto_version`) and a cipher list like MySQL's default; prefer the server's order.
- Optionally add `replication_source.tls` settings for versions and cipher suites, as `connection.tls` has for the source side.

### Tests

`extra/qa/tls_config_test.py` (added in `732410b`; Mondays in the nightly): `listener_protocol_versions` and `listener_cipher_suites` pass on the default policy and would fail if TLS 1.0 / 1.1 or a NULL, anonymous, export or RC4 suite were accepted there; `listener_legacy_openssl_policy` records what the listener accepts under the legacy policy and does not fail. The same test checks 43 `connection.ssl` / `connection.tls` settings towards a TLS source (client certificates, CA, CRL, ciphers, versions, identity): all behave, and all 51 cases pass.

**Update (2026-12-04, Jira):** fixed upstream by `25cadfc` (PBS-153: the listener's TLS context sets no_sslv2, no_sslv3, no_tlsv1 and no_tlsv1_1), merged into `pbt-init` as `7532ed4`. `tls_config_test.py` now requires the listener to refuse SSLv3, TLS 1.0 and TLS 1.1 under a permissive OpenSSL policy, and passes (51 cases). Jira still shows In Review.

@verified Verified on Linux (Ubuntu 24.04, GCC 14, the nightly's debug build of 2026-11-15, `pbt-init` @ `732410b`, upstream main @ `2b18690`) with MySQL 8.4.8, 2026-11-16, system OpenSSL 3.0.13. SSLv3 and the suites this OpenSSL lacks were offered with a hand-built ClientHello only.
