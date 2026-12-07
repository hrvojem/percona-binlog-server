# TLA+ model of storage crash recovery

`PbsStorage.tla` models how PBS writes its storage and how it recovers after a crash. It covers:

- `storage.cpp`
- `storage_core.cpp`
- the filesystem and S3 backends

What the model includes:

- **Writer:** one `fetch` / `pull` writer that streams the source's binlogs: create, magic payload, metadata, index, then appends with data fsync followed by a metadata update.
- **Purge:** a `purge_binlogs` run while the writer is down. It commits the new index first, then removes the files.
- **Kill:** the process exits and the page cache survives.
- **Power loss:** only what was fsynced survives. Unsynced directory entries and removals may or may not persist, independently per object. Unsynced file data survives as some prefix of the page cache.
- **Recovery:** every start runs the recovery logic from the `storage_core` constructor.

Invariants:

| Invariant | Meaning |
|---|---|
| `Recoverable` | the next start can always repair the storage |
| `ContentOk` | no unit is stored at the wrong offset |
| `NoLoss` | resuming never goes back behind a durable metadata or index update |
| `IndexContiguous` | the index names a contiguous run of the source's binlogs |

## Models

| Model | Source binlogs | Backend | Bounds | Result (2026-12-04) |
|---|---|---|---|---|
| `fs_consec` | 1, 2, 3 | file | 1 block, 2 faults, 1 purge | pass (4,043 states) |
| `s3_consec` | 1, 2, 3 | S3 | same | pass |
| `fs_big` / `s3_big` | 1, 2, 3 | file / S3 | 2 blocks, 3 faults, 2 purges | pass (20,042 / 8,253 states, about 5 min) |
| `fs_gap` | 1, 2, 4 | file | 1 block, 2 faults | `Recoverable` violated: a crash after the data file of `binlog.000004` is created but before the index lists it leaves an object recovery does not accept ("storage contains an object that is not referenced in the binlog index"). This is the known non-consecutive rotation case. The base-name-change case is a TODO in `collect_interrupted_rotation_objects()` and is not modelled. |

The model is sensitive to the design. Each of these deliberate mistakes violates `Recoverable` within seconds:

- dropping the data fsync before the metadata update
- updating the index before the new binlog's metadata

```sh
JAVA=/path/to/java TLA2TOOLS=/path/to/tla2tools.jar ./run_tlc.sh fs_consec
```

On test-infra: Java is in `~/ws/tla/jre`, the tools are in `~/ws/tla/tla2tools.jar`, and a copy of this directory is in `~/ws/tla/spec`.

`.cfg` files cannot hold sequences, so each `MC_*.tla` wrapper sets `Src`.

## Conformance with the binary

`shapes.py` and `conform.py` check that the C++ code matches the model:

1. Dump every reachable state. Use a `.cfg` without the `INVARIANTS` line, and pass `-deadlock` for `fs_gap`:
   ```sh
   ./run_tlc.sh fs_consec -dump dump_fs_consec
   ```
2. Extract each storage shape found at a start, together with the model's recovery decision. The decision is either "refuse", or the garbage to remove and the file to truncate:
   ```sh
   python3 shapes.py dump_*.dump > shapes.json
   ```
3. Run the real recovery on every shape and compare the outcome and the resulting objects with the model's:
   ```sh
   python3 conform.py shapes.json <binlog_server> <position-mode storage with binlog.000001..4> <workdir>
   ```
   `conform.py` rebuilds each shape as a real storage, using bytes from an existing storage. It then runs `binlog_server fetch` against a closed port, because `fetch` builds the storage (and so runs the recovery) before it connects.

On 2026-12-04, at 7532ed4, all 128 shapes from the `fs_consec`, `fs_gap` and `s3_consec` models agreed with the binary, including the 6 refused ones.

# TLA+ model of `pull` in GTID mode

`PbsPullGtid.tla` models `pull` in GTID (rewrite) mode, from `collector_context.cpp`, `pull_operation.cpp` and `easymysql/connection.cpp`, against a source that changes under it. The source follows MySQL's rules:

- **Commits:** anonymous transactions at `gtid_mode` OFF or OFF_PERMISSIVE, GTID transactions at ON_PERMISSIVE or ON. `gtid_mode` moves one step at a time.
- **Auto-position dump:**
  - ER 1236 unless `gtid_mode` is ON (MySQL 8.4: "this server has GTID_MODE = ON_PERMISSIVE instead of ON"), or when the source's `gtid_purged` is not a subset of the replica's set.
  - Otherwise the dump starts at the newest binlog whose `Previous_gtids` is a subset of the replica's set and skips the transactions the replica has.
  - ER 1236 on reaching an anonymous transaction.
- **Other source events:** FLUSH LOGS, PURGE (never a file a dump thread is reading), and restart (a new binlog on start-up).

On the PBS side:

- An empty storage adopts `@@gtid_purged`.
- Events are buffered, and complete transactions are flushed at checkpoints.
- On `CR_SERVER_LOST` or EOF, PBS discards the incomplete transaction, flushes and reconnects.
- **Any other fetch error, including every ER 1236, makes `pull` exit.** `ExitOnDumpError = FALSE` models the alternative: reconnect instead.
- PBS can be killed, and connections can drop.

Bounds: 3 transactions, 3 files, 3 `gtid_mode` steps from ON, 1 source restart, 1 kill, 1 drop.

| Model | Checks | Result (2026-12-04) |
|---|---|---|
| `pull_exitsafe` (current code) | `NoDuplicates`, `OnlySourceGtids`, `NoHoles` | pass (592,727 states) |
| `pull_exit` (current code) | plus `ExitOnlyWhenHopeless` | violated, see below |
| `pull_exitknown` (current code) | exits other than the three classes below | none (592,727 states) |
| `pull_exitother` (current code) | exits other than classes 1 and 3 | class 2 is reachable |
| `pull_retry` (reconnect on dump errors) | all of the above, plus the liveness property `CatchesUp` | pass (844,164 states) |

`Hopeless` means no auto-position client could ever continue. It holds in two cases:

- something is stored and the source purged GTIDs that PBS lacks;
- an anonymous transaction lies on the dump's path, and a GTID that PBS lacks was committed after it.

The current code exits in three situations that are not hopeless, where a later reconnect would succeed:

1. The source is below `gtid_mode=ON` at the moment `pull` (re)connects, and later returns to ON.
2. A dump that started at ON reaches an anonymous transaction (committed after the source stepped down to OFF_PERMISSIVE) with no missing GTID after it, and the source later rotates. The next dump would start in the new file. This class comes from the model only.
3. The storage is empty, and the source purges between `SELECT @@GLOBAL.gtid_purged` and `COM_BINLOG_DUMP_GTID`. A reconnect re-reads `gtid_purged`.

In the `source_change_test` `gtid_mode` walk on MySQL 8.4.8, every `pull` exit was class 1, at OFF, OFF_PERMISSIVE and ON_PERMISSIVE.

# TLA+ model of `pull` in position mode

`PbsPullPosition.tla` models `pull` in position mode, from `collector_context.cpp`, `storage.cpp` and `storage_core.cpp`.

On the PBS side:

- **Resume:** an empty storage dumps without a name, from the source's first binlog. Otherwise PBS dumps from the last stored binlog's name and flushed size.
- **Artificial ROTATE with a binlog open:** the same name must come with PBS's own position. If it doesn't, `pull` exits with "unexpected binlog position in artificial rotate event". Another name closes the open binlog.
- **Artificial ROTATE with nothing open** (after a restart): `open_binlog()` appends to the last stored binlog, refuses an older one, and creates a new one.
- **A ROTATE or STOP in the stream** is stored and closes the binlog.
- **A lost connection or EOF:** PBS discards the incomplete transaction, flushes, keeps the binlog open and reconnects. Any other error exits.
- PBS can be killed, and connections can drop.

On the source side (MySQL):

- consecutive binlog names; ER 1236 for a name not in the index or a position past the end; an artificial ROTATE first and at every binlog switch;
- FLUSH LOGS, PURGE, a clean shutdown (STOP), a crash (no closing event) and start-up (a new binlog);
- optionally, `LossyCrash` (`sync_binlog` ≠ 1: a crash can lose trailing transactions a dump already sent) and `MaxResets` (`RESET BINARY LOGS AND GTIDS`).

Bounds: 3 transactions, 4 binlogs, 1 restart, 1 crash, 1 kill and 1 drop.

| Model | Source | Checks | Result (2026-12-04) |
|---|---|---|---|
| `pullpos` | `sync_binlog=1`, no resets | `StoredIsSourcePrefix`, `StoredBinlogsComplete`, `NoDuplicates`; `ExitOnlyWhenHopeless` (judged when `pull` exits); liveness `CatchesUp` | pass (1,542,404 states, about 5 min with 4 workers) |
| `pullpos_lossy` | `sync_binlog` ≠ 1 | the same | `StoredIsSourcePrefix` violated: PBS keeps a transaction the source lost in a crash. This is the MySQL hazard every replica shares, not a PBS bug |
| `pullpos_reset` | one `RESET BINARY LOGS` | the same | `StoredIsSourcePrefix` violated: ticket 25 (PBS-141). PBS resumes at its stored size in the new `binlog.000001` and appends the new server's events after its own closing ROTATE |

Unlike GTID mode, position mode has no exit that a reconnect would get past. Its only dump error, a purged or reset binlog, is permanent.

The model is sensitive to the flush before a reconnect. Without it, the next artificial ROTATE carries a position PBS no longer agrees with, and TLC finds the "unexpected binlog position" exit in 7 steps.

# TLA+ model of the listener reading while the collector writes

`PbsListener.tla` models one replica's dump (position mode) reading the storage while the collector writes it. It covers `network_service.cpp`, `sender_context.cpp`, `sender_single_file_context.cpp`, `storage.cpp` and `storage_core.cpp`.

The collector side:

- A new binlog is the magic payload only, and its creation finishes the previous binlog for readers.
- The preamble, transactions and ROTATE are buffered.
- A checkpoint flushes up to the last transaction boundary, which the reader context marks only after a transaction or a ROTATE.
- `close_binlog()` drops whatever is past that boundary.

The reader side:

- The preamble needs the first two events.
- A finished binlog without them fails with "Failed to fetch preamble block from storage".
- At the flushed end of the last binlog the reader waits; at the end of any other binlog it moves on.
- The replica may reconnect from where it is.

| Model | Checks | Result (2026-12-04) |
|---|---|---|
| `listener_nocrash` | `NoReaderError`, `GotIsPrefix` (the replica gets the stored stream in order), liveness `CatchesUp`; with a `pull` kill (`MaxKills` 1) | pass (3,306 states) |
| `listener_crash` | the same, with one source crash right after a rotation (ticket 6's trigger) | `NoReaderError` violated: ticket 107 |

In `listener_crash`, the collector closes the new binlog with only its preamble buffered, so that binlog stays magic-only. Any reader that reaches it is dropped, and so is every retry. The binary does the same: see `reader_after_source_crash_test.py`.

An earlier version of this model let a checkpoint split the preamble, which gave a FORMAT_DESCRIPTION-only binlog and a different error ("Failed to determine size of PREVIOUS_GTIDS_LOG event"). The binary does not do that. With `checkpoint_size` `"1"`, every fsync slowed by 30 ms and 10 caught-up clients over 60 rotations, the two preamble events were processed 0.3 ms apart and nothing failed. The model now follows the boundary rule above.

## GTID mode: `PbsListenerGtid.tla`

`PbsListenerGtid.tla` models auto-positioning replicas of a rewrite-mode storage. It covers `sender_context.cpp`, `sender_single_file_context.cpp`, `collector_context.cpp` and `reader_context.cpp`.

The collector side:

- Transactions are written in steps, with checkpoints in between.
- A full binlog is closed (its ROTATE flushed), and then the next one is created.
- `pull` can be killed and the source connection can drop.
- After a (re)start, `pull` continues the last binlog. It writes the preamble again only if that binlog holds just the magic, and its first transaction skips the rotation check (`is_fresh()`).

The reader side:

- One replica, starting from any GTID set (with gaps, and with GTIDs PBS does not have yet).
- It auto-positions to the first binlog whose GTIDs it does not all have, receives what it lacks, skips the rest, and may reconnect. It is also reconnected whenever `pull` is killed.

| Model | Checks | Result (2026-12-04) |
|---|---|---|
| `listener_gtid_nosplit` | `NoReaderError`, `NothingAfterRotate`, `StoredOnce`, `ExactlyOnce` (no transaction twice, none the replica had), `NoGaps`; liveness `CatchesUp`. Closing and creating a binlog is one step | pass (49,640 states) |
| `listener_gtid_split` | the same, with a kill possible between the two steps | Before the PBS-165 fix: `NothingAfterRotate` violated. The restarted `pull` continued the closed binlog and stored the next transaction behind its ROTATE; the replica's checks still passed without that invariant (79,400 states). Since the fix (upstream `cb2e46c`/`aaa11e9`, merged 2026-12-07), a new process starts the next binlog when the last one has events, and the model follows that rule: pass (95,632 states; `nosplit` 82,152) |

### Checked against the binary: `kill_point_test.py`

`kill_point_test.py` kills `pull` at the storage system calls that correspond to the writer steps of these models, then restarts it. On 2026-12-05, with MySQL 8.4.8, the results were:

- **Position mode:** every kill point passes.
- **GTID mode:** `create_next`, `meta_new` and `index_new` reproduce PBS-165. After the fix was merged on 2026-12-07, all five pass.

The window for PBS-165 is wider than `PbsListenerGtid.tla` shows. The model creates the next binlog in one step. In the code, creating it takes three steps: the data file, its metadata, and the index entry. A kill anywhere before the index lists the new binlog makes recovery remove that binlog as a leftover of an interrupted rotation. The restarted `pull` then continues the closed binlog. So the whole span from flushing the ROTATE to updating the index is the PBS-165 window, not just the step before the file is created.
