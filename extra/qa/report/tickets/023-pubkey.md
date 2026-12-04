---
number: 23
anchor: pubkey
title: `fetch` and `pull` cannot authenticate without SSL as a `caching_sha2_password` user
type: Bug
component_line: easymysql (MySQL connection)
jira: PBS-133
jira_overview: PBS-133
status: open
status_text: Open
priority: Medium
component: easymysql (connection), connection configuration
reached: `connection.ssl.mode = disabled` with any password user on MySQL 8.x, the only way on 9.x
---
### Summary

Over a connection without TLS, the `caching_sha2_password` plugin can send the password only RSA-encrypted with the server's public key, unless the server already has the password hash cached from an earlier login. The client gets that key only when `MYSQL_OPT_GET_SERVER_PUBLIC_KEY` or `MYSQL_SERVER_PUBLIC_KEY` is set. `easymysql::connection` sets the SSL and timeout options but neither of these (`src/easymysql/connection.cpp`), and the connection configuration has no setting for them, so with `connection.ssl.mode = disabled` the full authentication fails:

```
unable to establish connection to mysql server
```

### Reproduction

On a MySQL 8.4.8 and on a 9.7.2 server, create `CREATE USER 'pwuser'@'%' IDENTIFIED WITH caching_sha2_password BY '...'` with `REPLICATION SLAVE`, then run `binlog_server fetch` as that user before anything else logs in with it:

- `connection.ssl.mode = disabled`: exit 1 with the error above, on both versions;
- `connection.ssl.mode = preferred`: exit 0, on both versions.

The `mysql` client connects as such a user with `--ssl-mode=DISABLED --get-server-public-key` (the MTR test `ssl_connection` does this on MySQL 9.7).

### Impact

- On MySQL 8.0 and 8.4, SSL-disabled connections work only for users with `mysql_native_password` or, until the next server restart or `FLUSH PRIVILEGES`, after the user has logged in once over SSL.
- MySQL 9.x no longer has `mysql_native_password` on the server, so there is no reliable way to connect without SSL.
- The error message does not say that the server public key is the cause.
- The MTR test `ssl_connection` does not catch this: its step "1.0. SSL mode disabled" runs the utility with `ssl.mode = required`.

### Expected behaviour

With SSL disabled, the utility can authenticate as a `caching_sha2_password` user, as `mysql --get-server-public-key` and a replica with `GET_SOURCE_PUBLIC_KEY=1` can.

### Suggested fix

Add `connection.get_server_public_key` (boolean) and `connection.server_public_key_path` settings, and set `MYSQL_OPT_GET_SERVER_PUBLIC_KEY` and `MYSQL_SERVER_PUBLIC_KEY` from them in `easymysql::connection`. Include the client library's error text in the connection error.

### Tests

- MTR (added 2026-10-28): `binlog_streaming.fetch_ssl_disabled_caching_sha2` creates a `caching_sha2_password` user, empties the server's authentication cache (`FLUSH PRIVILEGES`), checks that `mysql --ssl-mode=DISABLED --get-server-public-key` connects as that user, and runs `fetch` with `ssl.mode = disabled`. It fails on MySQL 8.0.45, 8.4.8 and 9.7.2 with `unable to establish connection to mysql server`, and should pass after the fix.

@verified Verified on Linux (Ubuntu 24.04, GCC 14, debug build) against MySQL 8.4.8 and 9.7.2 servers. Open on upstream main @ `ee82afa`. Still open on upstream main @ `e73a817` (2026-10-28): the MTR test above fails on 8.0.45, 8.4.8 and 9.7.2; the PBS-33 / PBS-34 RSA key changes are on the listener side, not in `easymysql`.
