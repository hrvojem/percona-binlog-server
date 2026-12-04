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
