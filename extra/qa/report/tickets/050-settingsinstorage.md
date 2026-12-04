---
number: 50
anchor: settingsinstorage
title: With `local_settings_path` in the storage directory a fresh storage cannot be used
type: Bug
component_line: binsrv (instance_id, main_config, storage)
status: open
status_text: Open
priority: Low
component: binsrv (instance_id, main_config, storage)
reached: `instance.local_settings_path` equal to the storage directory of a `file://` storage
field_order: Status|Priority|Component|Introduced in
field.Introduced in: `985ef28` (PBS-41)
---
### Summary

`main_config` creates the `instance_id` file in `instance.local_settings_path` while the configuration is loaded, before the storage is opened. When that path is the directory of a `file://` storage, a fresh (empty) storage then holds `instance_id` and no metadata. Opening it fails with `storage is not empty but does not contain metadata`, so `fetch`, `pull`, `list` and the other modes never get started.

### Reproduction

1. Create an empty directory `/data/pbs` and a configuration with `"storage": {"backend": "file", "uri": "file:///data/pbs"}` and `"instance": {"local_settings_path": "/data/pbs"}`.
2. Run `binlog_server fetch <config>`: exit 1, `storage is not empty but does not contain metadata`. `list` and `pull` fail the same way.
3. The directory now holds only `instance_id`.

### Impact

Keeping all of PBS's state in one directory is a natural setup, and the README's example value for `local_settings_path` (`/var/lib/pbs`) is also a natural place for the storage. The error points at the storage rather than at `local_settings_path`, so the cause is hard to find. An existing storage may behave differently from a fresh one: when the setting is added to a storage that already has metadata, `instance_id` is an unexpected file beside the binlogs.

### Expected behaviour

Either the configuration is refused with a message saying that `local_settings_path` must not be the storage directory, or the storage ignores `instance_id` (and `instance_id.tmp`).

### Suggested fix

In `main_config`, compare the canonical `local_settings_path` with the canonical storage path of a `file` backend (and with the `fs_buffer_directory` of S3). Refuse the configuration if either lies inside the other. Document the restriction next to `local_settings_path` in the README.

### Tests

`extra/qa/telemetry_test.py`, case `settings_in_storage` (every night): a known failure of this ticket.

@verified Verified on Linux (Ubuntu 24.04, GCC 14, debug build) against MySQL 8.4.8, on `pbt-init` @ `1238eaa` (upstream main @ `2d7dc80`).
