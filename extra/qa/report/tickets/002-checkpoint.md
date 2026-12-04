---
number: 2
anchor: checkpoint
title: Storage checkpointing settings are ignored
type: Bug
component_line: regression · binsrv/storage
jira: PBS-69
jira_overview: PBS-69
status: fixed
status_text: Fixed upstream
article_status: Fixed upstream in `3804c25` (PS-69, #198)
priority: High
component: binsrv/storage
reached: Every `fetch` / `pull` with `checkpoint_size` or `checkpoint_interval` set
field_order: Status|Priority|Component|Introduced in
field.Introduced in: `7f8cb69` (#189)
---
### Summary

`storage.checkpoint_size` and `storage.checkpoint_interval` have no effect. `binsrv::storage` never copies them from the configuration into `checkpoint_size_bytes_` and `checkpoint_interval_seconds_`, which keep their default value of zero. So `size_checkpointing_enabled()` and `interval_checkpointing_enabled()` (`storage.hpp:148-155`) always return `false`, and the flush check in `storage::write_event()` (`storage.cpp:170-185`) never fires.

### Cause

Commit `7f8cb69` ("Rework storage layer abstractions to support simultaneous reads and writes (part 2)", #189) moved the constructor logic into `storage_core::storage_core` but dropped this block. The checkpoint fields stayed in `storage`:

```
const auto &checkpoint_size_opt{storage_config.get<"checkpoint_size">()};
if (checkpoint_size_opt.has_value()) {
  checkpoint_size_bytes_ = checkpoint_size_opt->get_value();
}
const auto &checkpoint_interval_opt{storage_config.get<"checkpoint_interval">()};
if (checkpoint_interval_opt.has_value()) {
  checkpoint_interval_seconds_ =
      std::chrono::seconds{checkpoint_interval_opt->get_value()};
}
```

### User impact

- Data reaches the storage backend only when a binlog file is closed (rotation) or the utility shuts down.
- S3 storage keeps each whole binlog file in memory until rotation.
- After a crash or `kill -9`, the whole current binlog is lost, not just the data since the last checkpoint.
- In `pull` mode, replicas connected through COM_BINLOG_DUMP cannot see the current binlog until it rotates.
- The startup log still prints the configured values (`logger_helpers.cpp:190-193`), so the problem is invisible.

### Why tests did not catch it

`mtr/binlog_streaming/t/checkpointing.test` sets the options, runs `fetch` and checks only the final result, which is the same with or without checkpoints.

### Expected behaviour

With `checkpoint_size = S`, committed data not yet on the backend never exceeds about S plus one transaction. With `checkpoint_interval = T`, buffered complete transactions are flushed on the first event after T has passed.

### Suggested fix

- Restore the block above in `storage::storage` (`storage.cpp:47`), reading `config.root().get<"storage">()`.
- Extend `checkpointing.test` to check that the current binlog grows on the backend before rotation.

### Resolution

Fixed upstream in `3804c25` ("PS-69 fix: Storage checkpointing settings are ignored (#198)"), which restores the block above in the `storage` constructor.

### Tests

- `tests/storage_property_test.cpp`: `StorageRespectsCheckpointSize` requires that complete transactions not yet on disk stay below `checkpoint_size`. It failed on every run before the fix (shrinking to a single 64-byte transaction with `checkpoint_size` 64) and passes after it.
- `extra/qa/repro_broken_checkpointing.py` runs `pull` against a source and compares the source position with the on-disk file size (not run against a server).
- `checkpointing.test` still checks only the final result; extending it to check for flushes before rotation is still worth doing.

@verified Verified by the storage property test, failing before the fix and passing after it, on macOS (Homebrew LLVM 21) and on Linux (GCC 14, debug and ASAN builds).
