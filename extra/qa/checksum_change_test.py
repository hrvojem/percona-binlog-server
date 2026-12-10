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

"""The source's binlog_checksum changed while 'pull' runs.

A MySQL source can switch binlog_checksum between CRC32 and NONE at any time
(SET GLOBAL; it rotates its binlog), and its replicas follow. Cases (one JSON
line each) for --mode:

  <mode>/flip         CRC32 -> NONE -> CRC32, transactions in each phase
  <mode>/to_none      CRC32 -> NONE, and it stays NONE
  position/start_none NONE from the start

'pull' (checkpoint_size 1) runs with a MySQL replica connected from the
start (by GTID in GTID mode, by file and position otherwise). Each case
checks that 'pull' is still running after the load, that the replica ends
with the source's rows, that 'pull' stops cleanly on SIGTERM, that 'list'
works, that a 'fetch' afterwards exits 0 and leaves a complete copy (byte
equal in position mode, every transaction once and in order in GTID mode),
and that a new replica from scratch gets the source's rows.

In GTID mode (rewrite mode) PBS refuses a binlog without checksums ("rewrite
is supported in gtid replication mode only when all events received from
the MySQL server have checksums"): 'pull' exits and every later 'fetch' or
'pull' fails at the same binlog, also after the source is back on CRC32
(ticket 108, PBS-190).

Uses the helpers of fetch_crash_test.py and pull_replica_test.py. Example:

  PYTHONPATH=~/ws/qa/pylib python3 checksum_change_test.py \\
    --mysql-basedir ~/ws/dist/mysql-8.4.8-linux-glibc2.28-x86_64-minimal \\
    --binsrv ~/ws/percona-binlog-server-build-debug_gcc14/binlog_server \\
    --workdir ~/ws/qa/checksum --mode gtid
"""
import argparse
import json
import shutil
import signal
import subprocess
import sys
import time
from pathlib import Path

import fetch_crash_test as harness
import pull_replica_test as replication


def command(binsrv, *args, timeout=120):
    binsrv.write_config()
    try:
        r = subprocess.run([str(binsrv.binary), *args[:1], str(binsrv.config_path), *args[1:]],
                           capture_output=True, text=True, timeout=timeout,
                           env={"AWS_EC2_METADATA_DISABLED": "true", "PATH": "/usr/bin:/bin"})
        return r.returncode, (r.stdout + r.stderr)[-600:]
    except subprocess.TimeoutExpired:
        return None, f"timeout {timeout}s"


def txns(source, tag, n=5):
    for i in range(n):
        source.sql("START TRANSACTION; " + " ".join(
            f"INSERT INTO qa.t (payload) VALUES (REPEAT('{tag}{i}', 50));" for _ in range(3)) + " COMMIT")


def wait_equal(source, replica, seconds=60):
    expected = replication.checksum(source)
    deadline = time.monotonic() + seconds
    got = replication.checksum(replica)
    while got != expected and time.monotonic() < deadline:
        time.sleep(2); got = replication.checksum(replica)
    return expected, got


def errors(log_path: Path):
    if not log_path.exists():
        return []
    return [l[-300:] for l in log_path.read_text(errors="replace").splitlines()
            if "error" in l.lower() or "fatal" in l.lower() or "checksum" in l.lower()][-6:]


def case(args, mode, name):
    gtid = mode == "gtid"
    BASE, BIN, PORT = args.mysql_basedir, args.binsrv, args.port
    work = args.workdir / mode / name
    shutil.rmtree(work, ignore_errors=True); work.mkdir(parents=True)
    source = harness.MySQLServer(BASE, work / "source", PORT, gtid, server_id=1)
    replica = harness.MySQLServer(BASE, work / "replica", PORT + 1, gtid, server_id=2)
    harness.SERVER = source
    binsrv = harness.BinlogServer(BIN, work / "binsrv", PORT, gtid)
    harness.BINSRV = binsrv
    r = {"case": f"{mode}/{name}"}
    pull = None
    source.start(); replica.start()
    try:
        if name == "start_none":
            source.sql("SET GLOBAL binlog_checksum = 'NONE'")
        source.reset(); binsrv.reset()
        binsrv.checkpoint_size = "1"
        pull = replication.start_pull(binsrv, PORT + 2, work / "pull.err")
        txns(source, "a")
        time.sleep(2)
        start = "SOURCE_AUTO_POSITION=1" if gtid else "SOURCE_LOG_FILE='binlog.000001', SOURCE_LOG_POS=4"
        replication.replicate_from_pull(replica, PORT + 2, gtid, start)
        if name in ("flip", "to_none"):
            source.sql("SET GLOBAL binlog_checksum = 'NONE'")
        txns(source, "b")
        if name == "flip":
            source.sql("SET GLOBAL binlog_checksum = 'CRC32'")
        txns(source, "c")
        time.sleep(5)
        r["pull_alive_after_load"] = pull.poll() is None
        r["pull_exit_during"] = pull.poll()
        expected, got = wait_equal(source, replica)
        r["replica_equal"] = expected == got
        r["replica_status"] = replica.sql(
            "SELECT c.SERVICE_STATE, c.LAST_ERROR_NUMBER, c.LAST_ERROR_MESSAGE, a.SERVICE_STATE, "
            "a.LAST_ERROR_NUMBER, a.LAST_ERROR_MESSAGE FROM performance_schema.replication_connection_status c, "
            "performance_schema.replication_applier_status_by_coordinator a").strip()[:400]
        replica.sql("STOP REPLICA")
        if pull.poll() is None:
            pull.send_signal(signal.SIGTERM)
            try:
                pull.wait(timeout=90)
            except subprocess.TimeoutExpired:
                pull.kill(); pull.wait()
        r["pull_exit"] = pull.returncode
        pull = None
        r["log_errors"] = errors(binsrv.log_path)
        r["pull_stderr"] = (work / "pull.err").read_text(errors="replace")[-400:]
        r["list"] = command(binsrv, "list")
        # a fresh fetch to the end
        code, out = command(binsrv, "fetch", timeout=180)
        r["fetch_after"] = {"exit": code, "out": out[-300:], "log": errors(binsrv.log_path)[-3:]}
        r["source_binlogs"] = source.binlog_names()
        r["stored_binlogs"] = binsrv.indexed_binlogs()
        try:
            harness.FetchCrashMachine.check_complete_copy(None)
            r["copy"] = "complete"
        except Exception as error:  # noqa
            r["copy"] = str(error)[:400]
        # a second replica-from-scratch over the stored data
        pull = replication.start_pull(binsrv, PORT + 2, work / "pull2.err")
        replication.replicate_from_pull(replica, PORT + 2, gtid, start)
        expected, got = wait_equal(source, replica)
        r["replica_from_scratch_equal"] = expected == got
        if expected != got:
            r["replica_from_scratch_status"] = replica.sql(
                "SELECT c.LAST_ERROR_NUMBER, c.LAST_ERROR_MESSAGE, a.LAST_ERROR_NUMBER, a.LAST_ERROR_MESSAGE "
                "FROM performance_schema.replication_connection_status c, "
                "performance_schema.replication_applier_status_by_coordinator a").strip()[:400]
        replica.sql("STOP REPLICA")
    except Exception as error:  # noqa
        r["exception"] = repr(error)[:600]
    finally:
        if pull is not None and pull.poll() is None:
            pull.terminate()
            try:
                pull.wait(timeout=90)
            except subprocess.TimeoutExpired:
                pull.kill()
        replica.stop(); source.stop()
        r["binsrv_log_tail"] = binsrv.log_tail(6)[-800:]
        if not args.keep:
            shutil.rmtree(work, ignore_errors=True)
    r["ok"] = ("exception" not in r and r.get("pull_alive_after_load") is True
               and r.get("replica_equal") is True and r.get("pull_exit") == 0
               and r.get("list", [None])[0] == 0
               and r.get("fetch_after", {}).get("exit") == 0
               and r.get("copy") == "complete"
               and r.get("replica_from_scratch_equal") is True)
    print(json.dumps(r), flush=True)
    return r


CASES = {"gtid": ["flip", "to_none"],
         "position": ["flip", "to_none", "start_none"]}


def main():
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    parser.add_argument("--mysql-basedir", type=Path, required=True)
    parser.add_argument("--binsrv", type=Path, required=True)
    parser.add_argument("--workdir", type=Path, required=True)
    parser.add_argument("--port", type=int, default=24960)
    parser.add_argument("--mode", choices=["position", "gtid"],
                        default="position")
    parser.add_argument("--keep", action="store_true",
                        help="keep each case's working directory")
    args = parser.parse_args()
    args.mysql_basedir = args.mysql_basedir.expanduser()
    args.binsrv = args.binsrv.expanduser()
    # mysqld resolves a relative datadir against its basedir
    args.workdir = args.workdir.expanduser().resolve()
    results = [case(args, args.mode, name) for name in CASES[args.mode]]
    failed = [r["case"] for r in results if not r.get("ok")]
    print(json.dumps({"cases": len(results), "failures": len(failed),
                      "failed": failed}), flush=True)
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())
