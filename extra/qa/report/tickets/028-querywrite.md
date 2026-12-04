---
number: 28
anchor: querywrite
title: Query operations rewrite metadata.json when the configuration adds encryption
short_title: Query operations rewrite `metadata.json` when the configuration adds encryption
type: Bug
component_line: binsrv (storage)
jira: PBS-100
jira_overview: PBS-100
status: open
status_text: In review (Jira)
priority: Low
component: binsrv (storage_core)
related: PBS-87
reached: `list` / `search_by_*` with an `encryption` section against a storage created without encryption
---
### Summary

`list`, `search_by_timestamp` and `search_by_gtid_set` open the storage in `querying_only` mode, which is meant to read it and nothing else: it skips the `.tmp` cleanup and tolerates the in-between states of a running writer. The storage constructor still has one write that does not check the mode. When the storage's `metadata.json` has no encryption format but the configuration has an `encryption` section, it stores the format and calls `save_metadata()` (`storage_core.cpp:174-178`). A query run therefore rewrites `metadata.json` of a storage created without encryption. The neighbouring metadata write for a fresh storage (`storage_core.cpp:153-155`) already runs only in streaming mode; this one has no such check.

### Reproduction

1. Create a storage without encryption (any `fetch`, or a `storage` object in streaming mode).
2. Run `binlog_server list` with the same configuration plus an `encryption` section and a keyring holding its `kek_id`.
3. `metadata.json` has changed: it now records the encryption format.

### Impact

- A read-only operation changes the storage. Operators who keep one configuration for every mode, and turn on encryption before restarting `fetch`, get the change from whichever command runs first.
- `list` and `search_by_*` may run while `fetch` / `pull` is writing. The save uses the same deterministic `metadata.json.tmp` name as the writer, so the two can collide (PBS-87 describes the same race between two writers).
- A `list` run with a wrong configuration commits the storage to encryption without any binlog being encrypted.

### Expected behaviour

Opening a storage in `querying_only` mode never changes any object. The upgrade to an encrypted storage happens only in the writing modes.

### Suggested fix

Guard the save at `storage_core.cpp:174-178` with the construction mode, as the fresh-storage case at `storage_core.cpp:153-155` does: in `querying_only` mode update the in-memory format only, or leave it unchanged.

### Tests

- `tests/storage_property_test.cpp`: `StorageQueryingLeavesItUnchanged` runs a generated sequence of storage operations, then opens the storage for queries with the same settings or, for a storage without encryption, with encryption added. It requires every object to be byte-identical before and after. It fails within a few runs, shrinking to an empty operation list: `opening the storage for queries changed it: 'metadata.json' changed`. Without the added encryption it passes.
- `StorageQueryingLeavesItUnchangedOnS3` runs the same property on the S3 backend. It has not been run yet.

@verified Verified on Linux (Ubuntu 24.04, GCC 14, debug build) with the property test, on `pbt-init` @ `8d4313b` (upstream main @ `fd8a2d5`).
