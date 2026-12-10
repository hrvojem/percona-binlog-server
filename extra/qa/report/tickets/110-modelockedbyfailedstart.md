---
number: 110
anchor: modelockedbyfailedstart
title: A first `fetch` that fails before storing anything still writes the replication mode into `metadata.json`, so the corrected configuration is refused
short_title: A failed first start locks an empty storage to its replication mode
type: Bug
component_line: binsrv/storage (storage_core start-up)
jira: PBS-60
jira_overview: PBS-60
status: open
status_text: Open
priority: Low
component: binsrv/storage (storage_core)
related: PBS-80, PBS-98
reached: A new storage whose first `fetch` or `pull` uses the wrong `replication.mode` for the source, for example GTID mode against a source with `gtid_mode` OFF
---
### Summary

When `storage_core` opens an empty storage for `fetch` or `pull`, it writes `metadata.json` with the configured replication mode right away (`src/binsrv/storage_core.cpp:153-158`). It does so before connecting to the source. If the first run then fails, for example because GTID mode was configured for a source with `gtid_mode` OFF, the storage holds nothing but `{"version":1,"mode":"gtid"}`. The next run with the corrected configuration (`"mode": "position"`, no `rewrite` section) is refused by `validate_metadata()` (`storage_core.cpp:1107`) with "replication mode provided to initialize storage differs from the one stored in metadata". The message does not say that the storage holds no binlogs, or that deleting `metadata.json` is the way out.

### Steps to reproduce

1. Start MySQL 8.4.8 with `gtid_mode` OFF and commit a few transactions.
2. Run `fetch` on an empty storage with `"mode": "gtid"` and a `rewrite` section. It exits 1 with "The replication sender thread cannot start in AUTO_POSITION mode: this server has GTID_MODE = OFF instead of ON". The storage now holds `metadata.json` only, with `"mode":"gtid"`.
3. Change the configuration to `"mode": "position"`, remove `rewrite`, and run `fetch` again. It exits 1 with "replication mode provided to initialize storage differs from the one stored in metadata", and nothing is stored.

### Expected behaviour

A storage that holds only its metadata has no binlogs to protect, so a different replication mode should be accepted and the metadata rewritten. Alternatively, write `metadata.json` together with the first binlog. At the least, the error should say that the storage is empty and that removing `metadata.json` resets it.

### Tests

Rechecked with an ad-hoc script (case `pbs60`), not part of the nightly.

@verified Reproduced on 2026-12-10 with MySQL 8.4.8 and the merged debug build (`626c7ad`, code unchanged by the 0.5.0 version bump in `753a385`). First reported against 0.4.1 (PBS-60, 2026-09-25).
