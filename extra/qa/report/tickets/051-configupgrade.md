---
number: 51
anchor: configupgrade
title: A 0.4.x configuration does not load after the upgrade, and each start names only one missing section
type: Bug
component_line: binsrv (main_config), documentation
jira: PBS-123
jira_overview: PBS-123
status: open
status_text: Open
priority: Low
component: binsrv (main_config), README
reached: Any deployment upgraded from 0.4.x with an unchanged configuration, in every mode
field_order: Status|Priority|Component|Introduced in|Related
related: PBS-125 (replication_source should not be mandatory)
field.Introduced in: `dc74780` (PBS-3, `replication_source`) and `9387ff1` (PBS-41, `instance`)
---
### Summary

Since the 0.4.1 release two configuration sections became mandatory: `replication_source` (the `pull` listener, PBS-3) and `instance` (PBS-41). A configuration that worked with 0.4.1 is refused in every mode, and the error names one section at a time: first `unable to extract "instance"`, then, once `instance` is added, `unable to extract "replication_source"`. The README describes both sections but has no upgrade notes, and `replication_source` is required even in modes that never start the listener (`fetch`, `list`, `search_by_*`, `purge_binlogs`).

### Reproduction

1. Take a configuration accepted by `pbs-0.4.1` (for example the README example of that release).
2. Run the current build: `binlog_server list <config>` prints `{"version":1,"status":"error","message":"unable to extract \"instance\""}` and exits 1.
3. Add `"instance": {"local_settings_path": "..."}` and run it again: `unable to extract "replication_source"`, exit 1.
4. Only with both sections added does it start. The storage itself needs nothing: the current build lists, searches, resumes and serves a storage written by 0.4.1 (plain, encrypted, and one left by a killed `fetch`).

### Impact

- Every existing deployment stops working on upgrade until its configuration is edited: a cron `fetch` fails until someone reads its output, a `pull` service does not start.
- The message does not say that the section is new and mandatory, nor where it is documented; the second missing section shows up only after the first is fixed.
- A `fetch`-only deployment has to configure a listener it never starts, including a non-empty user and password in `replication_source.authentication` and a valid `server_uuid`.

### Expected behaviour

Either an upgraded configuration keeps working, or a single start lists every missing mandatory section and says where it is documented; the README has a section on upgrading from 0.4.x.

### Suggested fix

- Make `replication_source` optional and require it only in `pull` mode (it configures `pull`'s listener).
- Report a missing mandatory section as such, for example `configuration section "instance" is missing (mandatory since 0.5.0, see the README "instance" section)`, and check every section before failing.
- Add "Upgrading from 0.4.x" to the README and the release notes: the new sections, with an example.

### Tests

`extra/qa/upgrade_test.py`, case `old_config` (every night, both modes): it reports both messages, and passes as long as the current build refuses the old configuration naming `instance`. Its other cases (`plain_takeover`, `encrypted_takeover`, `killed_takeover`) show that the storage format needs no migration.

@verified Verified on Linux (Ubuntu 24.04, GCC 14) with `pbs-0.4.1` (release build) and the current debug build, `pbt-init` @ `5d9c870` (upstream main @ `2d7dc80`), against MySQL 8.4.8, in position and GTID mode.
