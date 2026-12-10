---
number: 66
anchor: telemetrysymlink
title: Telemetry reports are written through symlinks, under a temporary name that can be predicted
type: Bug
component_line: security · binsrv (telemetry), util (file helpers)
jira: PBS-172
jira_overview: PBS-172
status: open
status_text: Open
priority: Medium
component: binsrv (telemetry), util (file_operations_helpers)
related: PBS-130, PBS-168 (code audit epic)
reached: `pull` with telemetry on (the default) and a telemetry directory that another account can write to
---
### Summary

`telemetry` writes each report as `<unix seconds>-<tag uuid>.tmp` and renames it to `.json` (`telemetry.cpp:187-216`). The tag is random per process, but it is part of the name of every finished report, and the next time stamp is the previous one plus `scrape_interval`, give or take a few seconds. `util::write_file_content()` opens the temporary file with a plain `ofstream` in truncate mode (`file_operations_helpers.cpp:102-105`), with neither `O_EXCL` nor `O_NOFOLLOW`, so a symlink planted under that name is followed and its target overwritten with the report. The `std::filesystem::permissions()` call that sets 0644 on the renamed report follows symlinks too.

The default directory, `/usr/local/percona/telemetry/pbs`, is by design one that another component (the telemetry agent) reads and cleans. The packages do not create it, so who can write there depends on the installation; that is the condition this ticket rests on. PBS-130 has the same root cause for the storage directory.

### Reproduction

1. Start `pull` with the smallest telemetry intervals (first report after 20 s, then one every 10 s) and wait for the first report, `1794838703-acf25104-….json`.
2. As the attacker would: take the tag from that name and plant symlinks `<second>-<tag>.tmp` for the next 25 seconds, all pointing at a canary file of mode 0600 outside the directory.
3. 24 seconds later the canary holds a telemetry report (`{"db_instance_id":"…","pillar_version":"0.5.0","uptime":"40"}`) and its mode is 0644. The two reports written meanwhile are symlinks to the canary.

### Impact

- An account that can write to the telemetry directory (the agent's group, or a second PBS instance's user in the shared-directory setup) reads the tag from an existing report and plants symlinks for the next few time stamps. At the next report, a file of its choosing that PBS can write (the keyring, `binlog.index`, `metadata.json`, the configuration) is replaced by about 100 bytes of JSON. Losing the keyring makes every encrypted binlog unrecoverable.
- `persist_instance_id()` has the same pattern with a fixed `instance_id.tmp`, in a directory that is normally private to the operator.

### Expected behaviour

A symlink in the telemetry directory is never written through.

### Suggested fix

Create the temporary file with `open(O_WRONLY | O_CREAT | O_EXCL | O_NOFOLLOW | O_CLOEXEC, 0644)`, add fresh randomness to its name, and set the mode with `fchmod` on that descriptor before the rename. A shared helper would also serve PBS-130 and the `instance_id` file.

### Tests

`extra/qa/file_security_test.py`, case `telemetry_symlinks` (added in `7746110`; Fridays in the nightly), listed in `extra/qa/nightly/qa_known_failures.txt`.

@verified Verified on Linux (Ubuntu 24.04, GCC 14, the nightly's debug build of 2026-11-15; `pbt-init` @ `384d200` changes no product code after it, upstream main @ `2b18690`) with MySQL 8.4.8, 2026-11-16: the canary's content and mode. Who can write to the telemetry directory of a real installation was not examined.
