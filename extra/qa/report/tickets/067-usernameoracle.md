---
number: 67
anchor: usernameoracle
title: Once a replica has logged in, the listener's first reply tells an unauthenticated client whether a user name is the configured one
type: Bug
component_line: security · minimysql (network_service)
jira: PBS-142
jira_overview: PBS-142
status: fixed
status_text: Fixed upstream
article_status: Fixed upstream in `ffdaf38` (PBS-142)
priority: High
component: minimysql (network_service, connection_context)
reached: Any host that can reach the `pull` listener, no login needed
---
**Update (2026-12-02): fixed upstream.** Upstream `ffdaf38` (PBS-142) makes the listener behave like MySQL: once a login has populated the authentication cache, fast authentication is tried for any user name, and any failure (user name or scramble) falls back to "perform full authentication" instead of an immediate ERR 1045. An empty password is refused at once for every name. Re-checked on the merge `1363d49` (debug build, MySQL 8.4.8, position and GTID mode): `listener_login_test` `user_name_probe` passes, both names get the same first reply before and after a login; the merged MTR suite, including the extended `rs_authentication`, fails only in known tests. A side effect: a wrong scramble on the fast path no longer gets a verdict, so checking a guess takes the full (RSA or TLS) path; `guess_rate` and `listener_packet_fuzzer` follow the new flow in `57fb2f2`, and the known-failure entry is removed.

### Summary

`network_service::check_if_in_auth_cache()` (`network_service.cpp:319-323`) is true when some client has passed full authentication since the start and the client's user name equals the configured one. The authentication then takes one of two visibly different paths (`network_service.cpp:719-734`):

- cached and the configured user: fast authentication only; a wrong scramble is answered at once with ERR 1045 (access denied);
- anything else: the server first sends the `caching_sha2_password` "perform full authentication" packet (`01 04`) and waits for the client; the user name is checked only later.

The comment above the branch says this is "just like MySQL Server", but MySQL falls back to full authentication when the fast path fails, so both cases look the same there.

### Reproduction

Two connections to `pull`, each sending a client greeting with 32 random bytes as the `caching_sha2_password` response, one with the configured user name and one with another name:

- before any client has logged in: both get `01 04` (perform full authentication);
- after one successful login of the configured user: the configured name gets ERR 1045 at once, the other name still gets `01 04`.

### Impact

- One connection per guess tells an unauthenticated client whether a name is the replication user, and whether any replica has logged in since the restart. With the user name known, online password guessing is the only barrier left, and the listener has no limit on attempts.
- `require_secure_transport` does not help: the same probe works over TLS.

### Expected behaviour

The authentication exchange does not depend on whether the user name is the configured one.

### Suggested fix

Take the fast path for every user name once the cache is set and fall through to full authentication on a mismatch, as MySQL does; or always send `0x04` when the fast path fails.

### Tests

`extra/qa/listener_login_test.py`, case `user_name_probe` (added in `7746110`; Sundays in the nightly), listed in `extra/qa/nightly/qa_known_failures.txt`. Not added: a property in `tests/replication_source_property_test.cpp`.

@verified Verified on Linux (Ubuntu 24.04, GCC 14, the nightly's debug build of 2026-11-15; `pbt-init` @ `384d200` changes no product code after it, upstream main @ `2b18690`) with MySQL 8.4.8, 2026-11-16.
