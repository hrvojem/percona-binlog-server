---
number: 48
anchor: securetransporterr
title: Under `require_secure_transport` the `pull` listener refuses a plain client without an error packet
type: Bug
component_line: minimysql (network_service)
status: open
status_text: Open
priority: Low
component: minimysql (network_service)
reached: A client that connects without TLS to a `pull` configured with `require_secure_transport: true`
field_order: Status|Priority|Component|Introduced in
field.Introduced in: `6b0960f` (PBS-31 part 3)
---
### Summary

With `replication_source.require_secure_transport: true`, `network_service` refuses a client whose greeting does not ask for TLS: it logs `client did not request SSL/TLS whereas server requires secure transport` and closes the connection (`co_return false`). It sends no error packet, so the client reports only a lost connection.

### Reproduction

1. Start `pull` with an `ssl` section (certificate and key) and `require_secure_transport: true`.
2. Connect with `mysqlbinlog --read-from-remote-server --ssl-mode=DISABLED ...`: it exits with 1 and prints `ERROR: Failed on connect: Lost connection to MySQL server during query`.
3. A client with `--ssl-mode=REQUIRED` connects afterwards and copies the binlogs: `pull` keeps serving.

### Impact

The refusal itself is correct. A user who forgot to enable TLS on a replica or client sees a lost connection, which reads like a network or server fault, and has to find the reason in the `pull` log.

### Expected behaviour

As MySQL does: an ERR packet with ER_SECURE_TRANSPORT_REQUIRED (3159, SQLSTATE HY000, "Connections using insecure transport are prohibited while --require_secure_transport=ON.") before the connection is closed. A replica then reports error 3159 in `LAST_IO_ERROR`.

### Suggested fix

In the `require_secure_transport` branch of the greeting handling, send an encoded error packet (as `connection_context::generate_encoded_access_denied()` does for a wrong password) before returning `false`.

### Tests

`extra/qa/pull_tls_test.py`, case `plain_refused_when_required` (every night): it expects the refusal to name 3159 or "insecure transport"; it fails today and is a known failure of this ticket.

@verified Verified on Linux (Ubuntu 24.04, GCC 14, debug build) with `mysqlbinlog` of MySQL 8.4.8, on `pbt-init` @ `110a027` (upstream main @ `6b0960f`).
