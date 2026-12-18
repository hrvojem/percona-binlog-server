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

"""A reconnect inside one 'pull' against a restart, when the source changes.

A new 'pull' process opens the storage, recovers and validates it, loads the
keys and starts a new binlog in rewrite mode. A reconnect inside a running
'pull' does none of that: the storage, the open binlog and the rewrite
numbering carry over (PBS-202 was found there). The cases where the source
changes (source_change_test.py, keyring_test.py, ...) are tested with a new
process; here each change is made twice:

  reconnect  'pull' runs throughout; its replication connection is killed
             on the source (or the source goes away), the change is made
             while 'pull' waits 'idle_time' before connecting again;
  restart    'pull' is stopped with SIGTERM before the change and started
             again after it.

Changes (scenarios):

  rotations  control: three FLUSH BINARY LOGS with transactions between
             them; both variants must end with an exact copy;
  crash      the source is killed with SIGKILL and started again (its last
             binlog ends without ROTATE or STOP);
  reset      RESET BINARY LOGS AND GTIDS on the source, then transactions:
             binlog.000001 is a new, unrelated file;
  identity   another server (another server_uuid, its own binlog.000001)
             takes the source's port, as a promoted replica would;
  purge      binlogs 'pull' has not received are purged on the source.

Each variant ends with 'pull' stopped by SIGTERM, then a fresh 'fetch'. It
records: whether 'pull' was still running, whether it reached an exact copy
on its own, the error lines of its log, whether the storage is a prefix of
the source (fetch_crash_test.py's checks), and whether the 'fetch' afterwards
reaches an exact copy. A case passes when both variants agree on these and
neither has a storage that is not a prefix of the source while 'pull' logged
no error (silent damage). What the outcome should be is the business of the
harnesses above; this one reports where a reconnect differs from a restart.

One JSON line per case and a summary line. Uses the helpers of
fetch_crash_test.py and source_change_test.py. Example:

  PYTHONPATH=~/ws/qa/pylib python3 pull_reconnect_test.py \\
    --mysql-basedir ~/ws/dist/mysql-8.4.8-linux-glibc2.28-x86_64-minimal \\
    --binsrv ~/ws/percona-binlog-server-build-debug_gcc14/binlog_server \\
    --workdir ~/ws/qa/pull-reconnect --mode gtid
"""

import argparse
import json
import os
import shutil
import signal
import subprocess
import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

import fetch_crash_test as harness  # noqa: E402
import source_change_test as change  # noqa: E402

SCENARIOS = ["rotations", "crash", "reset", "identity", "purge"]
VARIANTS = ["reconnect", "restart"]
# 'pull' waits this long before connecting again, which leaves the time to
# make a change while it is disconnected
IDLE_TIME = 6
# a SIGTERM with an idle source takes up to read_timeout (ticket 43, PBS-116)
READ_TIMEOUT = 5
CATCH_UP_SECONDS = 60
STOP_SECONDS = 20
WORKLOAD = change.WORKLOAD


class Pull:
    """One 'binlog_server pull' on the harness's storage."""

    def __init__(self, binsrv):
        self.binsrv = binsrv
        binsrv.write_config()
        self.stderr_path = binsrv.workdir / "pull.stderr"
        self.process = subprocess.Popen(
            [str(binsrv.binary), "pull", str(binsrv.config_path)],
            stdout=subprocess.DEVNULL, stderr=self.stderr_path.open("ab"),
            env=dict(os.environ, AWS_EC2_METADATA_DISABLED="true"))

    def running(self) -> bool:
        return self.process.poll() is None

    def stop(self) -> dict:
        """SIGTERM; 'exit' is None when it was still running before."""
        code = self.process.poll()
        result = {"exit": code}
        if code is None:
            self.process.send_signal(signal.SIGTERM)
            try:
                result["stop_exit"] = self.process.wait(timeout=STOP_SECONDS)
            except subprocess.TimeoutExpired:
                self.process.kill()
                self.process.wait()
                result["stop_exit"] = "killed"
        return result


def dump_connections(server) -> list:
    return server.sql(
        "SELECT ID FROM information_schema.processlist WHERE COMMAND "
        "LIKE 'Binlog Dump%'").split()


def disconnect(server) -> int:
    """Kills the replication connections on the source; 'pull' connects
    again after IDLE_TIME."""
    connections = dump_connections(server)
    for connection in connections:
        try:
            server.sql(f"KILL {connection}")
        except RuntimeError:
            pass
    return len(connections)


def caught_up(machine) -> bool:
    try:
        machine.check_complete_copy()
        return True
    except (harness.Failure, OSError, ValueError, KeyError):
        return False


def wait_caught_up(machine, pull: Pull, seconds: float) -> bool:
    deadline = time.monotonic() + seconds
    while time.monotonic() < deadline:
        if caught_up(machine):
            return True
        if not pull.running():
            return caught_up(machine)
        time.sleep(1)
    return False


def storage_is_prefix(machine) -> "tuple[bool, str]":
    try:
        machine.storage_holds_prefixes()
        return True, ""
    except (harness.Failure, OSError, ValueError, KeyError) as failure:
        return False, str(failure)[:300]


def run_variant(args, scenario: str, variant: str) -> dict:
    gtid = args.mode == "gtid"
    base = args.workdir / scenario / variant
    shutil.rmtree(base, ignore_errors=True)
    source = harness.MySQLServer(args.mysql_basedir, base / "source",
                                 args.port, gtid, server_id=1)
    other = None
    harness.SERVER = source
    harness.BINSRV = binsrv = harness.BinlogServer(
        args.binsrv, base / "binsrv", args.port, gtid)
    binsrv.idle_time = IDLE_TIME
    binsrv.read_timeout = READ_TIMEOUT
    result = {"variant": variant}
    if scenario == "identity":
        # initialised now, so that taking over the port is quick
        other = harness.MySQLServer(args.mysql_basedir, base / "other",
                                    args.port, gtid, server_id=2)
        other.start()
        other.stop()
    source.start()
    pull = None
    try:
        machine = change.new_machine()
        machine.start_from_scratch()
        machine.run_workload(WORKLOAD)
        pull = Pull(binsrv)
        if not wait_caught_up(machine, pull, CATCH_UP_SECONDS):
            result["setup_error"] = "pull did not catch up before the change"
            result["errors"] = change.error_lines(binsrv)
            return result
        log_lines = len(binsrv.log_path.read_text(errors="replace")
                        .splitlines())

        # the change, with 'pull' disconnected (reconnect) or stopped
        # (restart)
        if variant == "restart":
            result["first_pull"] = pull.stop()
        elif scenario not in ("crash", "identity"):
            result["killed_connections"] = disconnect(source)
        started = time.monotonic()
        if scenario == "rotations":
            for _ in range(3):
                source.sql("FLUSH BINARY LOGS")
                machine.run_workload(WORKLOAD)
        elif scenario == "crash":
            source.process.kill()
            source.process.wait()
            source.process = None
            source.start()
            machine.run_workload(WORKLOAD)
        elif scenario == "reset":
            source.sql("RESET BINARY LOGS AND GTIDS")
            machine.run_workload(WORKLOAD)
        elif scenario == "identity":
            result["first_uuid"] = \
                source.sql("SELECT @@GLOBAL.server_uuid").strip()
            source.stop()
            harness.SERVER = other
            other.start()
            other.reset()
            result["second_uuid"] = \
                other.sql("SELECT @@GLOBAL.server_uuid").strip()
            machine.run_workload(WORKLOAD)
        elif scenario == "purge":
            for _ in range(3):
                machine.run_workload(WORKLOAD)
                source.sql("FLUSH BINARY LOGS")
            names = source.binlog_names()
            source.sql(f"PURGE BINARY LOGS TO '{names[-1]}'")
            result["purged_to"] = names[-1]
        result["change_seconds"] = round(time.monotonic() - started, 1)
        if variant == "reconnect" and scenario not in ("crash", "identity") \
                and result["change_seconds"] >= IDLE_TIME:
            result["note"] = ("the change took longer than idle_time: 'pull' "
                              "may have connected again in the middle of it")

        if variant == "restart":
            # every start of binlog_server rewrites its log file
            log_lines = 0
            pull = Pull(binsrv)
        result["caught_up"] = wait_caught_up(machine, pull, CATCH_UP_SECONDS)
        result["pull"] = pull.stop()
        pull = None
        result["errors"] = change.error_lines(binsrv, log_lines)
        result["storage_is_prefix"], mismatch = storage_is_prefix(machine)
        if mismatch:
            result["mismatch"] = mismatch
        result["stored"] = binsrv.indexed_binlogs()
        result["source_binlogs"] = harness.SERVER.binlog_names()
        after = change.integrity(machine)
        result["fetch_reaches_exact_copy"] = after["reaches_exact_copy"]
        if not after["reaches_exact_copy"]:
            result["fetch_error"] = after.get("copy_error", "")[:300]
    finally:
        if pull is not None:
            pull.stop()
        source.stop()
        if other is not None:
            other.stop()
    return result


# logged while the source is down, which only a running 'pull' sees
TRANSIENT_ERRORS = ("unable to establish connection to mysql server",)


def lasting_errors(variant: dict) -> list:
    return [line for line in variant.get("errors", [])
            if not line.startswith(TRANSIENT_ERRORS)]


def outcome(variant: dict) -> dict:
    """What the two variants must agree on."""
    return {
        "pull_running": variant.get("pull", {}).get("exit") is None,
        "caught_up": variant.get("caught_up"),
        "logged_errors": bool(lasting_errors(variant)),
        "storage_is_prefix": variant.get("storage_is_prefix"),
        "fetch_reaches_exact_copy": variant.get("fetch_reaches_exact_copy"),
    }


def run_case(args, scenario: str) -> dict:
    result = {"case": f"{args.mode}/{scenario}"}
    problems = []
    for variant in VARIANTS:
        try:
            result[variant] = run_variant(args, scenario, variant)
        except Exception as error:  # a crashing variant is itself a result
            result[variant] = {"exception":
                               f"{type(error).__name__}: {error}"[:400]}
            problems.append(f"{variant}: the harness failed: "
                            f"{result[variant]['exception']}")
            continue
        if "setup_error" in result[variant]:
            problems.append(f"{variant}: {result[variant]['setup_error']}")
            continue
        details = result[variant]
        if change.crashed(details["pull"].get("exit")) or \
                change.crashed(details["pull"].get("stop_exit")):
            problems.append(f"{variant}: pull crashed ({details['pull']})")
        if details.get("storage_is_prefix") is False and \
                not lasting_errors(details):
            problems.append(f"{variant}: the storage is not a prefix of the "
                            f"source and pull logged no error (silent "
                            f"damage): {details.get('mismatch', '')}")
    if not problems:
        outcomes = {variant: outcome(result[variant]) for variant in VARIANTS}
        result["outcomes"] = outcomes
        differences = [key for key in outcomes["reconnect"]
                       if outcomes["reconnect"][key] !=
                       outcomes["restart"][key]]
        if differences:
            result["differences"] = differences
            problems.append(
                "a reconnect and a restart end differently in: " +
                ", ".join(f"{key} ({outcomes['reconnect'][key]} after a "
                          f"reconnect, {outcomes['restart'][key]} after a "
                          f"restart)" for key in differences))
        if scenario == "rotations" and not all(
                outcomes[variant]["caught_up"] for variant in VARIANTS):
            problems.append("control: pull did not reach an exact copy")
    result["ok"] = not problems
    if problems:
        result["problems"] = problems
    return result


def main():
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    parser.add_argument("--mysql-basedir", type=Path, required=True)
    parser.add_argument("--binsrv", type=Path, required=True)
    parser.add_argument("--workdir", type=Path, required=True)
    parser.add_argument("--port", type=int, default=23470)
    parser.add_argument("--mode", choices=["gtid", "position"],
                        default="position")
    parser.add_argument("--cases", default=",".join(SCENARIOS))
    args = parser.parse_args()
    args.mysql_basedir = args.mysql_basedir.expanduser()
    args.binsrv = args.binsrv.expanduser()
    args.workdir.mkdir(parents=True, exist_ok=True)

    failed = []
    for scenario in args.cases.split(","):
        result = run_case(args, scenario)
        print(json.dumps(result), flush=True)
        if not result["ok"]:
            failed.append(result["case"])
    print(json.dumps({"summary": True, "failed": failed}), flush=True)
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())
