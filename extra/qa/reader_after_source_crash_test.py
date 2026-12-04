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

"""Clients of 'pull' after the source crashed right after a rotation.

The source rotates (FLUSH BINARY LOGS) and is killed with SIGKILL a second
later, before any transaction reaches the new binlog, then started again
(it creates one more binlog at start-up). In position mode 'pull' stores
the binlog left behind as the binlog magic only (ticket 6: its
FORMAT_DESCRIPTION and PREVIOUS_GTIDS_LOG are dropped by close_binlog()). A
debug build aborts on ticket 6's assertion first; the harness starts 'pull'
again, as an operator's service manager would. Then:

  mysqlbinlog_from_first   'mysqlbinlog --read-from-remote-server
                           --to-last-log' from the first binlog must read
                           every stored binlog and exit 0
  replica_from_first       a MySQL replica of 'pull' from the first binlog
                           must end with the source's data

Both fail on ticket 107: a dump that reaches a finished binlog holding only
the magic ends with "Failed to fetch preamble block from storage" and the
client cannot get past it (the TLA+ model extra/qa/tla/PbsListener.tla,
MC_listener_crash, finds the same).

One JSON line per case ('case', 'ok', details) and a summary line.
"""

import argparse
import json
import subprocess
import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

import fetch_crash_test as harness  # noqa: E402
import pull_replica_test as replication  # noqa: E402

CATCH_UP_SECONDS = 60


def stored_sizes(binsrv) -> dict:
    return {path.name: path.stat().st_size
            for path in sorted(Path(binsrv.storage).glob("binlog.0*"))
            if path.suffix != ".json"}


def main():
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    parser.add_argument("--mysql-basedir", type=Path, required=True)
    parser.add_argument("--binsrv", type=Path, required=True)
    parser.add_argument("--workdir", type=Path, required=True)
    parser.add_argument("--port", type=int, default=24850)
    parser.add_argument("--mode", choices=["position"], default="position",
                        help="GTID (rewrite) mode does not store the "
                        "source's binlog names, so the case does not arise")
    args = parser.parse_args()

    work = args.workdir
    source = harness.MySQLServer(args.mysql_basedir, work / "source",
                                 args.port, False, server_id=1)
    replica = harness.MySQLServer(args.mysql_basedir, work / "replica",
                                  args.port + 1, False, server_id=2)
    harness.SERVER = source
    harness.BINSRV = binsrv = harness.BinlogServer(
        args.binsrv, work / "binsrv", args.port, False)
    pull_port = args.port + 2
    results = []
    setup = {}
    source.start()
    replica.start()
    pull = None
    try:
        machine = harness.FetchCrashMachine()
        machine.start_from_scratch()
        machine.run_workload([{"rows": [200], "ddl": False}])
        pull = replication.start_pull(binsrv, pull_port,
                                      work / "pull.stderr")
        time.sleep(3)
        source.sql("FLUSH BINARY LOGS")
        time.sleep(1)
        source.process.kill()
        source.process.wait()
        source.process = None
        time.sleep(2)
        source.start()
        for _ in range(5):
            source.sql("INSERT INTO qa.t (payload) VALUES (REPEAT('y', 100))")
        time.sleep(5)
        setup["pull_exit_after_crash"] = pull.poll()
        if pull.poll() is not None:
            # a debug build aborts on ticket 6's assertion; start it again
            pull = replication.start_pull(binsrv, pull_port,
                                          work / "pull.stderr")
            time.sleep(5)
        # stop pull and start it again: its exit flushes what it buffered,
        # so the last binlog ends with the inserts and every binlog before
        # it is finished
        pull.terminate()
        pull.wait(timeout=120)
        pull = replication.start_pull(binsrv, pull_port, work / "pull.stderr")
        time.sleep(3)
        setup["stored"] = stored_sizes(binsrv)
        setup["source_binlogs"] = source.binlog_names()
        setup["magic_only_binlogs"] = [
            name for name, size in setup["stored"].items()
            if size == 4 and name != max(setup["stored"])]
        print(json.dumps({"setup": setup}), flush=True)
        first = setup["source_binlogs"][0]
        expected = replication.checksum(source)

        run = subprocess.run(
            [str(args.mysql_basedir / "bin" / "mysqlbinlog"),
             "--read-from-remote-server", "--host=127.0.0.1",
             f"--port={pull_port}", f"--user={replication.PULL_USER}",
             f"--password={replication.PULL_PASSWORD}",
             "--get-server-public-key", "--ssl-mode=DISABLED",
             "--to-last-log", first],
            capture_output=True, text=True, timeout=300)
        results.append({
            "case": "mysqlbinlog_from_first", "ok": run.returncode == 0,
            "exit": run.returncode,
            "stderr": [line for line in run.stderr.splitlines()
                       if "Warning" not in line][-2:]})
        print(json.dumps(results[-1]), flush=True)

        replication.replicate_from_pull(
            replica, pull_port, False,
            f"SOURCE_LOG_FILE='{first}', SOURCE_LOG_POS=4")
        deadline = time.monotonic() + CATCH_UP_SECONDS
        got = replication.checksum(replica)
        while got != expected and time.monotonic() < deadline:
            time.sleep(2)
            got = replication.checksum(replica)
        results.append({
            "case": "replica_from_first", "ok": got == expected,
            "source": expected, "replica": got,
            "io_thread": replica.sql(
                "SELECT SERVICE_STATE, LAST_ERROR_NUMBER, LAST_ERROR_MESSAGE "
                "FROM performance_schema.replication_connection_status"
            ).strip()[:200]})
        print(json.dumps(results[-1]), flush=True)
        log = binsrv.log_path.read_text(errors="replace")
        preamble_errors = log.count("Failed to fetch preamble block")
        for result in results:
            if not result["ok"]:
                result["pull_preamble_errors"] = preamble_errors
    except (harness.Failure, RuntimeError, OSError,
            subprocess.SubprocessError) as failure:
        results.append({"case": "setup", "ok": False,
                        "error": str(failure)[:400]})
        print(json.dumps(results[-1]), flush=True)
    finally:
        if pull is not None and pull.poll() is None:
            pull.terminate()
        replica.stop()
        source.stop()
    failed = [result["case"] for result in results if not result["ok"]]
    print(json.dumps({"cases": len(results), "failures": len(failed),
                      "failed": failed}))
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())
