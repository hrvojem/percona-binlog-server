---
number: 113
anchor: packagedconfig
title: The packaged `main_config.json` does not load as shipped, is world-readable in the .deb packages although it holds the listener password, and the packages create no directory, user or service for it
short_title: Packaged sample configuration unusable as shipped, world-readable in .debs
type: Bug
component_line: packaging (debian/rules, rpm spec), main_config.json
status: open
status_text: Open
priority: Low
component: packaging, main_config.json
related: PBS-139, PBS-129
reached: A fresh install of any 0.5.0 package, then `binlog_server fetch|pull|list /etc/percona-binlog-server/main_config.json`
---
### Summary

Every 0.5.0 package installs the repository's `main_config.json` unchanged as `/etc/percona-binlog-server/main_config.json` (a conffile, `%config(noreplace)` in the RPMs). Nothing else is installed: there is no systemd unit, no service user, and no data, log or local-settings directory.

- **It does not load.** Any operation fails at once with `error validating instance config: local_settings_path does not exist`, because no package creates `/var/lib/pbs`. Past that point, the file would still not work: the storage and keyring point at `/home/user/vault` and `/home/user/keyring/keyring/keyring_data.json`, `connection.ssl` requires `verify_identity` with certificates under `/etc/mysql/` that do not exist, the source user is `root` with an empty password, and `logger.file` is the relative `binsrv.log`, so the log lands in whatever directory the command is started from.
- **Modes differ by format.** The .deb packages install it `0644 root:root`, the RPMs `0640 root:root`. The file carries the listener's `rpl_user` / `rpl_password` (PBS-139). An operator who fills in the source password keeps those modes, so on Debian and Ubuntu every local user can read the replication credentials.

Upgrades and removal behave well: a changed file survives `apt-get remove` and a reinstall, `apt-get purge` removes it, the RPMs keep it as `main_config.json.rpmsave`, and no package touches the storage directory.

### Steps to reproduce

1. Install any 0.5.0 package, for example on Ubuntu 24.04 with the Percona repository enabled.
2. `stat -c '%a' /etc/percona-binlog-server/main_config.json` prints `644` (`640` on the RPM targets).
3. `binlog_server list /etc/percona-binlog-server/main_config.json` prints `{"version":1,"status":"error","message":"error validating instance config: local_settings_path does not exist"}`.

### Expected behaviour

- Install the configuration `0640` (or `0600`) in every package format, owned by the user PBS runs as.
- Ship a sample that loads once the source connection is filled in: an existing `local_settings_path` created by the package (for example `/var/lib/percona-binlog-server`), an absolute log path, and no TLS files or listener credentials that do not exist. Alternatively, install it as an example under `/usr/share/doc` and leave `/etc` empty.
- Consider a service user and a systemd unit for `pull`, which is meant to run permanently.

### Tests

Ad hoc, 2026-12-10, as in [[111]], on noble, resolute, trixie, Oracle Linux 8 and 9, CentOS Stream 10 and Amazon Linux 2023.

@verified Reproduced on 2026-12-10 with the release artifacts of tag `pbs-0.5.0` (`194b340`).
