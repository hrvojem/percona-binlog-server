---
number: 68
anchor: samplecredentials
title: The packaged sample configuration ships a listener user and password, and the `pull` listener always binds every IPv4 interface
type: Bug
component_line: security · sample files (main_config.json), minimysql (network_service), packaging
jira: PBS-139
jira_overview: PBS-139
status: open
status_text: Open
priority: Low
component: main_config.json, packaging (debian, rpm), minimysql (network_service)
related: PBS-123
reached: `pull` started from the packaged configuration with only `connection` and `storage` edited
---
### Summary

Both packages install the repository's `main_config.json` as `/etc/percona-binlog-server/main_config.json`. Its `replication_source.authentication` is `rpl_user` / `rpl_password` (`main_config.json:52-56`). The section is mandatory in every mode (PBS-123), and validation only requires a non-empty password. `pull` always starts the listener, bound to `0.0.0.0:<port>` (`network_service.cpp:1225-1227`): there is no bind address setting and no way to turn the listener off.

### Impact

- An operator who wants `pull` only as a continuous backup edits `connection` and `storage` and has no reason to touch the listener's credentials. Anyone who can reach the port (3307 in the sample) then logs in with the published user and password and dumps every stored binlog, decrypted by PBS when the storage is encrypted.
- The sample also has `connection.user: root` with an empty password and `logger.level: debug`.

### Expected behaviour

A fresh installation does not serve binlogs to a published user and password, and the listener can be limited to an interface or turned off.

### Suggested fix

- Ship the sample with a placeholder password that validation rejects (for example refuse the literal `rpl_password`, or an obviously invalid value).
- Add `replication_source.bind_address`, defaulting to the loopback address, and make the section optional outside `pull` (PBS-123).

### Tests

No test in the repository: what a fresh installation should do here is a product decision. Case `bind` of `~/ws/qa/secaudit/secaudit_listener.py` on the QA host records the listening address of a running `pull`: `0.0.0.0:<port>`. Not run: start `pull` from the packaged configuration with only `connection` and `storage` edited, and connect with `mysqlbinlog --user=rpl_user --password=rpl_password` from another host.

@verified The listening address verified on Linux (Ubuntu 24.04, the nightly's debug build of 2026-11-15) with `ss`, 2026-11-16; the credentials are those of `main_config.json` @ `384d200`. A package installation was not tested.
