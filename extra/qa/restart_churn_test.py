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

"""'pull' restarted many times under a light load (rewrite mode).

Since PBS-165 every start of rewrite mode opens a new binlog unless the last
one holds only the magic, and a clean stop writes a STOP event. A 'pull' that
is restarted often (a supervisor restarting it after crashes, a cron
'fetch') therefore leaves one binlog per start. This harness restarts 'pull'
--restarts times, alternately with SIGTERM and SIGKILL, with --per-start
transactions in between, and checks:

  - every start succeeds and the storage holds every transaction once, in
    order (check_complete_copy)
  - the time each stop takes, by signal: reported (with the source idle a
    SIGTERM takes up to connection.read_timeout, ticket 43 / PBS-116, so
    read_timeout is 5 s here instead of 60)
  - the number of binlogs, their sizes, the index size and the start time
    (until the listener answers) as the storage grows: reported, and the
    start time must not grow with the number of binlogs (the last fifth of
    the starts may take at most --slowdown times the first fifth)
  - a replica that follows 'pull' by GTID and one that follows it by file
    and position (both connected from the start, reconnecting by
    themselves) end with the source's rows
  - 'list' names every binlog, and 'purge_binlogs' up to the middle one
    (inclusive, as documented) removes exactly those
"""

import argparse
import json
import shutil
import signal
import socket
import statistics
import subprocess
import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

import fetch_crash_test as harness  # noqa: E402
import pull_replica_test as replication  # noqa: E402


def wait_listening(port: int, process, seconds: float = 60) -> float:
    started = time.monotonic()
    while time.monotonic() - started < seconds:
        if process.poll() is not None:
            raise harness.Failure(f"pull exited {process.returncode}")
        try:
            with socket.create_connection(("127.0.0.1", port), timeout=1):
                return time.monotonic() - started
        except OSError:
            time.sleep(0.05)
    raise harness.Failure("pull did not listen")


def command(binsrv, operation: str, *words) -> dict:
    run = subprocess.run([str(binsrv.binary), operation, *words],
                         capture_output=True, text=True, timeout=300)
    try:
        answer = json.loads(run.stdout)
    except ValueError:
        answer = {"raw": run.stdout[-300:]}
    return {"exit": run.returncode, "answer": answer,
            "stderr": run.stderr[-300:]}


def wait_rows(server, expected: str, seconds: float = 90) -> str:
    deadline = time.monotonic() + seconds
    got = replication.checksum(server)
    while got != expected and time.monotonic() < deadline:
        time.sleep(2)
        got = replication.checksum(server)
    return got


def run(args) -> dict:
    work = args.workdir
    shutil.rmtree(work, ignore_errors=True)
    work.mkdir(parents=True)
    source = harness.MySQLServer(args.mysql_basedir, work / "source",
                                 args.port, True, server_id=1)
    by_gtid = harness.MySQLServer(args.mysql_basedir, work / "by-gtid",
                                  args.port + 1, True, server_id=2)
    by_position = harness.MySQLServer(args.mysql_basedir,
                                      work / "by-position", args.port + 3,
                                      True, server_id=3)
    harness.SERVER = source
    harness.BINSRV = binsrv = harness.BinlogServer(
        args.binsrv, work / "binsrv", args.port, True)
    pull_port = args.port + 2
    result = {"case": "gtid/churn", "restarts": args.restarts}
    pull = None
    for server in (source, by_gtid, by_position):
        server.start()
    try:
        source.reset()
        binsrv.reset()
        binsrv.checkpoint_size = "1"
        binsrv.rewrite_file_size = args.file_size
        binsrv.read_timeout = args.read_timeout
        storage = Path(binsrv.storage)
        pull = replication.start_pull(binsrv, pull_port,
                                      work / "pull.stderr")
        wait_listening(pull_port, pull)
        source.sql("INSERT INTO qa.t (payload) VALUES ('first')")
        deadline = time.monotonic() + 30
        while not (storage / "binlog.index").exists() and \
                time.monotonic() < deadline:
            time.sleep(0.5)
        replication.replicate_from_pull(by_gtid, pull_port, True,
                                        "SOURCE_AUTO_POSITION=1")
        replication.replicate_from_pull(
            by_position, pull_port, True,
            "SOURCE_AUTO_POSITION=0, SOURCE_LOG_FILE='binlog.000001', "
            "SOURCE_LOG_POS=4")
        starts = []
        stops = {"SIGTERM": [], "SIGKILL": []}
        growth = []
        for number in range(args.restarts):
            for _ in range(args.per_start):
                source.sql("INSERT INTO qa.t (payload) "
                           "VALUES (REPEAT('c', 200))")
            time.sleep(args.pause)
            how = signal.SIGTERM if number % 2 == 0 else signal.SIGKILL
            stopping = time.monotonic()
            pull.send_signal(how)
            pull.wait(timeout=120)
            stops[how.name].append(time.monotonic() - stopping)
            pull = replication.start_pull(binsrv, pull_port,
                                          work / "pull.stderr")
            starts.append(round(wait_listening(pull_port, pull), 3))
            binlogs = binsrv.indexed_binlogs()
            if number % max(1, args.restarts // 10) == 0 or \
                    number == args.restarts - 1:
                growth.append({
                    "restart": number + 1, "binlogs": len(binlogs),
                    "index_bytes": (storage / "binlog.index").stat().st_size,
                    "start_seconds": starts[-1]})
        source.sql("INSERT INTO qa.t (payload) VALUES ('last')")
        time.sleep(3)
        pull.terminate()
        pull.wait(timeout=120)
        problems = []
        try:
            harness.FetchCrashMachine().check_complete_copy()
        except harness.Failure as failure:
            problems.append("storage: " + str(failure)[:300])
        binlogs = binsrv.indexed_binlogs()
        sizes = [(storage / name).stat().st_size for name in binlogs]
        result["growth"] = growth
        result["stop_seconds"] = {
            name: {"median": round(statistics.median(values), 2),
                   "max": round(max(values), 2)}
            for name, values in stops.items() if values}
        result["binlogs"] = len(binlogs)
        result["binlog_bytes"] = {"min": min(sizes), "median":
                                  statistics.median(sizes),
                                  "max": max(sizes)}
        fifth = max(1, len(starts) // 5)
        first = statistics.median(starts[:fifth])
        last = statistics.median(starts[-fifth:])
        result["start_seconds"] = {"first_fifth": first, "last_fifth": last}
        if last > max(args.slowdown * first, first + 0.5):
            problems.append(f"the start takes {last}s after "
                            f"{len(binlogs)} binlogs, {first}s at first")
        pull = replication.start_pull(binsrv, pull_port,
                                      work / "pull.stderr")
        wait_listening(pull_port, pull)
        expected = replication.checksum(source)
        for name, server in (("by_gtid", by_gtid),
                             ("by_position", by_position)):
            got = wait_rows(server, expected)
            result[f"replica_{name}"] = {"source": expected, "replica": got}
            if got != expected:
                problems.append(f"replica {name}: {got}")
        pull.terminate()
        pull.wait(timeout=120)
        pull = None
        config = str(binsrv.config_path)
        listed = command(binsrv, "list", config)
        names = [entry.get("name") for entry in
                 listed["answer"].get("result", [])] \
            if isinstance(listed["answer"].get("result"), list) else None
        if listed["exit"] != 0 or names != binlogs:
            problems.append(f"list: exit {listed['exit']}, "
                            f"{str(names)[:200]}")
        half = binlogs[len(binlogs) // 2]
        purge = command(binsrv, "purge_binlogs", config, half)
        left = binsrv.indexed_binlogs()
        result["purge"] = {"to": half, "exit": purge["exit"],
                           "left": len(left)}
        if purge["exit"] != 0 or left != binlogs[len(binlogs) // 2 + 1:]:
            problems.append(f"purge_binlogs {half}: exit {purge['exit']}, "
                            f"{len(left)} binlogs left of {len(binlogs)}")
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
        for server in (by_position, by_gtid, source):
            server.stop()
        if not args.keep:
            shutil.rmtree(work, ignore_errors=True)


def main():
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    parser.add_argument("--mysql-basedir", type=Path, required=True)
    parser.add_argument("--binsrv", type=Path, required=True)
    parser.add_argument("--workdir", type=Path, required=True)
    parser.add_argument("--port", type=int, default=24980)
    parser.add_argument("--mode", choices=["gtid"], default="gtid")
    parser.add_argument("--restarts", type=int, default=200)
    parser.add_argument("--per-start", type=int, default=2,
                        help="transactions between two restarts")
    parser.add_argument("--pause", type=float, default=0.3)
    parser.add_argument("--file-size", default="64K",
                        help="replication.rewrite.file_size")
    parser.add_argument("--slowdown", type=float, default=3.0)
    parser.add_argument("--read-timeout", type=int, default=5,
                        help="connection.read_timeout of pull (seconds)")
    parser.add_argument("--keep", action="store_true")
    args = parser.parse_args()
    result = run(args)
    print(json.dumps(result), flush=True)
    print(json.dumps({"cases": 1, "failures": 0 if result["ok"] else 1,
                      "failed": [] if result["ok"] else [result["case"]]}))
    return 0 if result["ok"] else 1


if __name__ == "__main__":
    sys.exit(main())
