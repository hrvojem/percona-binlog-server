#!/usr/bin/env python3
# Copyright (c) 2026 Percona and/or its affiliates.
#
# This program is free software; you can redistribute it and/or modify
# it under the terms of the GNU General Public License, version 2.0,
# as published by the Free Software Foundation.
#
# This program is distributed in the hope that it will be useful,
# but WITHOUT ANY WARRANTY; without even the implied warranty of
# MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE.  See the
# GNU General Public License, version 2.0, for more details.
#
# You should have received a copy of the GNU General Public License
# along with this program; if not, write to the Free Software
# Foundation, Inc., 51 Franklin St, Fifth Floor, Boston, MA 02110-1301  USA

"""'pull' killed at the points the TLA+ models single out, exactly.

The models in tla/ (PbsStorage, PbsListener, PbsListenerGtid) step through
the collector's writes; each step is one storage system call on the file
backend. strace stops pull with SIGKILL at the entry of the Nth such call
on a given path (strace -P <path> -e inject=<call>:signal=KILL:when=N), so
each kill lands between two model steps, every run the same:

  create_next      openat of binlog.000002: the first binlog is closed
                   (its ROTATE flushed), the next not created yet - the
                   window of ticket 89 (PBS-165) in rewrite mode
  meta_new         the first rename of binlog.000002.json.tmp: the new
                   binlog's data file holds the magic, no metadata yet
  index_new        the second rename of binlog.index.tmp: the new binlog
                   has data and metadata, the index does not list it
  data_new         the second write to binlog.000002: its first events not
                   written yet
  flush_new        the second rename of binlog.000002.json.tmp: its first
                   events written and synced, its metadata not updated
  clean_restart    no kill: pull is stopped with SIGTERM at the same moment
                   as create_next would kill it; since PBS-165 that writes
                   a STOP event and the next start opens a new binlog

Then pull is started again and the load goes on through another rotation.
Each case (<mode>/<point>) checks what the models check:

  - pull's restart recovers the storage and pull keeps running
  - the storage holds the source's binlogs (position mode: byte for byte;
    GTID mode: every transaction, once, in order)
  - no stored binlog has events after its closing ROTATE
  - a MySQL replica of pull (connected before the kill, reconnecting by
    itself) ends with the source's rows
  - GTID mode: so does a second replica that follows pull by file and
    position (SOURCE_AUTO_POSITION=0), the consumer ticket 89 (PBS-165)
    leaves behind when transactions move
  - mysqlbinlog --read-from-remote-server --to-last-log reads every stored
    binlog through pull's listener

Position mode rotates by FLUSH BINARY LOGS on the source; GTID mode is
rewrite mode, which rotates by itself (rewrite.file_size 2K).
"""

import argparse
import json
import shutil
import subprocess
import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

import fetch_crash_test as harness  # noqa: E402
import pull_replica_test as replication  # noqa: E402

# point -> (file in the storage, system calls, which call)
POINTS = {
    "create_next": ("binlog.000002", "openat", 1),
    "meta_new": ("binlog.000002.json.tmp", "rename,renameat,renameat2", 1),
    "index_new": ("binlog.index.tmp", "rename,renameat,renameat2", 2),
    "data_new": ("binlog.000002", "write,writev,pwrite64,pwritev,pwritev2", 2),
    "flush_new": ("binlog.000002.json.tmp", "rename,renameat,renameat2", 2),
    "clean_restart": None,
}
ROTATE_EVENT = harness.ROTATE_EVENT


def wrapper(work: Path, binary: Path, storage: Path, point: str) -> Path:
    if POINTS[point] is None:
        return binary
    name, calls, when = POINTS[point]
    script = work / f"pull-killed-at-{point}"
    script.write_text(
        "#!/bin/sh\n"
        f"exec strace -f -qq -o /dev/null -P {storage / name} "
        f"-e trace={calls} -e inject={calls}:signal=KILL:when={when} "
        f"{binary} \"$@\"\n")
    script.chmod(0o755)
    return script


def events_after_rotate(storage: Path) -> list:
    found = []
    index = storage / "binlog.index"
    for line in index.read_text().splitlines():
        name = Path(line).name
        data = (storage / name).read_bytes()
        meta = json.loads((storage / f"{name}.json").read_text())
        events = harness.parse_events(data[:meta["size"]])
        for i, (_, code, _) in enumerate(events):
            if code == ROTATE_EVENT and i != len(events) - 1:
                found.append(f"{name}: {len(events) - 1 - i} event(s) after "
                             "its ROTATE")
                break
    return found


def replica_state(server) -> str:
    """Where a replica stands and why, when it lacks the source's rows."""
    try:
        return server.sql(
            "SELECT c.SERVICE_STATE, c.LAST_ERROR_NUMBER, "
            "c.LAST_ERROR_MESSAGE, a.LAST_ERROR_NUMBER, a.LAST_ERROR_MESSAGE "
            "FROM performance_schema.replication_connection_status c, "
            "performance_schema.replication_applier_status_by_coordinator a"
        ).strip()[:300]
    except RuntimeError as error:
        return str(error)[:200]


def load(source, rounds: int, rotate: bool):
    for i in range(rounds):
        source.sql("INSERT INTO qa.t (payload) VALUES (REPEAT('k', 300))")
        if rotate and i % 4 == 3:
            source.sql("FLUSH BINARY LOGS")


def run_case(args, gtid_mode: bool, point: str) -> dict:
    mode = "gtid" if gtid_mode else "position"
    work = args.workdir / f"{mode}-{point}"
    shutil.rmtree(work, ignore_errors=True)
    work.mkdir(parents=True)
    source = harness.MySQLServer(args.mysql_basedir, work / "source",
                                 args.port, gtid_mode, server_id=1)
    replica = harness.MySQLServer(args.mysql_basedir, work / "replica",
                                  args.port + 1, gtid_mode, server_id=2)
    harness.SERVER = source
    harness.BINSRV = binsrv = harness.BinlogServer(
        args.binsrv, work / "binsrv", args.port, gtid_mode)
    by_position = harness.MySQLServer(
        args.mysql_basedir, work / "by-position", args.port + 3, gtid_mode,
        server_id=3) if gtid_mode else None
    pull_port = args.port + 2
    result = {"case": f"{mode}/{point}"}
    pull = None
    source.start()
    replica.start()
    if by_position is not None:
        by_position.start()
    try:
        source.reset()
        binsrv.reset()
        binsrv.checkpoint_size = "1"
        binsrv.rewrite_file_size = "2K"
        binsrv.binary = wrapper(work, args.binsrv, Path(binsrv.storage),
                                point)
        pull = replication.start_pull(binsrv, pull_port,
                                      work / "pull.stderr")
        load(source, 2, rotate=False)
        deadline = time.monotonic() + 30
        while not (Path(binsrv.storage) / "binlog.index").exists() and \
                time.monotonic() < deadline:
            time.sleep(0.5)
        start = ("SOURCE_AUTO_POSITION=1" if gtid_mode else
                 "SOURCE_LOG_FILE='binlog.000001', SOURCE_LOG_POS=4")
        replication.replicate_from_pull(replica, pull_port, gtid_mode, start)
        if by_position is not None:
            replication.replicate_from_pull(
                by_position, pull_port, gtid_mode,
                "SOURCE_AUTO_POSITION=0, SOURCE_LOG_FILE='binlog.000001', "
                "SOURCE_LOG_POS=4")
        # drive the collector to the point
        deadline = time.monotonic() + 60
        if POINTS[point] is None:
            # as far as create_next: the first binlog closed by rotation
            storage = Path(binsrv.storage)
            while not (storage / "binlog.000002").exists() and \
                    time.monotonic() < deadline:
                load(source, 4, rotate=not gtid_mode)
            time.sleep(1)
            pull.terminate()
            pull.wait(timeout=120)
        while pull.poll() is None and time.monotonic() < deadline:
            load(source, 4, rotate=not gtid_mode)
        result["killed"] = pull.poll() is not None
        if not result["killed"]:
            result.update(ok=False, error="the kill point was not reached")
            return result
        result["stored_after_kill"] = {
            p.name: p.stat().st_size for p in
            sorted(Path(binsrv.storage).iterdir())}
        # start pull again, without strace
        binsrv.binary = args.binsrv
        pull = replication.start_pull(binsrv, pull_port,
                                      work / "pull.stderr")
        load(source, 12, rotate=not gtid_mode)
        time.sleep(3)
        result["pull_running"] = pull.poll() is None
        if not result["pull_running"]:
            result.update(ok=False, error="pull did not start again: " +
                          binsrv.log_tail(8)[-600:])
            return result
        # stop pull: its exit flushes everything it buffered
        pull.terminate()
        pull.wait(timeout=120)
        problems = []
        try:
            harness.FetchCrashMachine().check_complete_copy()
        except harness.Failure as failure:
            problems.append("storage: " + str(failure)[:300])
        after = events_after_rotate(Path(binsrv.storage))
        if after:
            problems.append("events after ROTATE: " + "; ".join(after))
        result["events_after_rotate"] = after
        pull = replication.start_pull(binsrv, pull_port,
                                      work / "pull.stderr")
        expected = replication.checksum(source)
        deadline = time.monotonic() + 60
        got = replication.checksum(replica)
        while got != expected and time.monotonic() < deadline:
            time.sleep(2)
            got = replication.checksum(replica)
        result["replica"] = {"source": expected, "replica": got}
        if got != expected:
            problems.append("replica: " + replica_state(replica))
        if by_position is not None:
            got = replication.checksum(by_position)
            deadline = time.monotonic() + 60
            while got != expected and time.monotonic() < deadline:
                time.sleep(2)
                got = replication.checksum(by_position)
            result["replica_by_position"] = {"source": expected,
                                             "replica": got}
            if got != expected:
                problems.append("replica by position: " +
                                replica_state(by_position))
        first = sorted(p.name for p in Path(binsrv.storage).glob(
            "binlog.0*") if p.suffix != ".json")[0]
        run = subprocess.run(
            [str(args.mysql_basedir / "bin" / "mysqlbinlog"),
             "--read-from-remote-server", "--host=127.0.0.1",
             f"--port={pull_port}", f"--user={replication.PULL_USER}",
             f"--password={replication.PULL_PASSWORD}",
             "--get-server-public-key", "--ssl-mode=DISABLED",
             "--to-last-log", first],
            capture_output=True, text=True, timeout=300)
        result["mysqlbinlog_exit"] = run.returncode
        if run.returncode != 0:
            problems.append("mysqlbinlog: " + " ".join(
                line for line in run.stderr.splitlines()
                if "Warning" not in line)[-200:])
        result["problems"] = problems
        result["ok"] = not problems
        return result
    except (harness.Failure, RuntimeError, OSError, ValueError,
            subprocess.SubprocessError) as failure:
        result.update(ok=False, error=str(failure)[:500])
        return result
    finally:
        if pull is not None and pull.poll() is None:
            pull.terminate()
        replica.stop()
        if by_position is not None:
            by_position.stop()
        source.stop()
        if not args.keep:
            shutil.rmtree(work, ignore_errors=True)


def main():
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    parser.add_argument("--mysql-basedir", type=Path, required=True)
    parser.add_argument("--binsrv", type=Path, required=True)
    parser.add_argument("--workdir", type=Path, required=True)
    parser.add_argument("--port", type=int, default=24950)
    parser.add_argument("--mode", choices=["position", "gtid"],
                        default="position")
    parser.add_argument("--points", default=",".join(POINTS))
    parser.add_argument("--keep", action="store_true",
                        help="keep the work directories")
    args = parser.parse_args()
    if not shutil.which("strace"):
        raise SystemExit("strace is needed")
    results = []
    for point in args.points.split(","):
        results.append(run_case(args, args.mode == "gtid", point))
        print(json.dumps(results[-1]), flush=True)
    failed = [r["case"] for r in results if not r["ok"]]
    print(json.dumps({"cases": len(results), "failures": len(failed),
                      "failed": failed}))
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())
