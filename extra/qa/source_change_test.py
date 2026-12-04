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

"""Checks how 'binlog_server fetch' reacts when the source changes under it.

Things that happen to a real source, each run against a storage that
already holds the source's binlogs, with the helpers of fetch_crash_test.py:

  reset    - RESET BINARY LOGS AND GTIDS on the source, which restarts its
             binlog sequence at binlog.000001 with new content. The storage
             still holds the old binlog.000001. What does the next fetch do?
  identity - the source is replaced by a different server (a different
             server_uuid, its own binlog.000001) on the same host and port,
             as a failover to a promoted replica would look. Does fetch
             notice it is a different server, or mix the two?
  purge    - the early binlogs are PURGEd on the source before anything is
             fetched, so binlog.000001 is gone. Can fetch start?
  restart  - the source mysqld is restarted while fetch is streaming. fetch
             should reconnect and end with an exact copy.

  gtid_mode, gtid_mode_mixed - the source walks gtid_mode OFF ->
             OFF_PERMISSIVE -> ON_PERMISSIVE -> ON and back down to OFF
             (with enforce_gtid_consistency) under constant traffic, while
             'pull' runs (restarted whenever it exits, as a service manager
             would) and a replica of 'pull' (position-based with a
             position-mode storage, auto-positioned with a GTID-mode one)
             is attached. Whatever 'pull' does, it must not crash, store a
             transaction twice or skip one silently: in position mode the
             storage must end an exact copy and the replica with the
             source's data; in GTID mode the stored GTIDs must be the
             source's first GTID transactions with no anonymous one
             skipped between them, a shorter storage needs an error in
             pull's log, and the replica must hold exactly the stored
             transactions. 'list', 'search_by_timestamp' and
             'search_by_gtid_set' must still work on the storage after.
             gtid_mode_mixed also commits, in each permissive mode, the
             other kind of transaction (explicit GTIDs in OFF_PERMISSIVE,
             gtid_next = ANONYMOUS in ON_PERMISSIVE), so binlogs hold both.

For each, the report says what fetch did (exit code, any error) and whether
the storage is still a valid copy of the current source. A non-zero exit
means at least one scenario left the storage corrupt or behaved wrongly.
"""

import argparse
import json
import os
import subprocess
import sys
import threading
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

import fetch_crash_test as harness  # noqa: E402
import pull_replica_test as replication  # noqa: E402

WORKLOAD = [{"rows": [2000, 60_000], "ddl": False},
            {"rows": [400], "ddl": True}]
BIG_WORKLOAD = [{"rows": [3000, 90_000], "ddl": False},
                {"rows": [300_000], "ddl": False},
                {"rows": [500, 70_000], "ddl": True}]
FETCH_TIMEOUT = 180


def fetch_once(binsrv) -> dict:
    process = binsrv.start_fetch()
    try:
        _, stderr = process.communicate(timeout=FETCH_TIMEOUT)
        tail = stderr.decode(errors="replace")[-500:]
    except subprocess.TimeoutExpired:
        process.kill()
        process.communicate()
        return {"exit": "timeout"}
    return {"exit": process.returncode, "stderr": tail if tail.strip() else ""}


def integrity(machine) -> dict:
    """The storage as a prefix of the current source, and as an exact copy
    after one more clean fetch."""
    report = {}
    try:
        machine.storage_holds_prefixes()
        report["storage_is_prefix_of_source"] = True
    except harness.Failure as failure:
        report["storage_is_prefix_of_source"] = False
        report["mismatch"] = str(failure)[:400]
    try:
        machine.fetch_to_the_end()
        report["reaches_exact_copy"] = True
    except harness.Failure as failure:
        report["reaches_exact_copy"] = False
        report["copy_error"] = str(failure)[:400]
    return report


def new_machine() -> "harness.FetchCrashMachine":
    machine = harness.FetchCrashMachine()
    machine.steps = []
    return machine


def scenario_reset(args) -> dict:
    gtid = args.mode == "gtid"
    source = harness.MySQLServer(args.mysql_basedir, args.workdir / "reset",
                                 args.port, gtid, server_id=1)
    harness.SERVER = source
    harness.BINSRV = binsrv = harness.BinlogServer(
        args.binsrv, args.workdir / "reset-binsrv", args.port, gtid)
    result = {"scenario": "reset"}
    source.start()
    try:
        machine = harness.FetchCrashMachine()
        machine.start_from_scratch()
        machine.run_workload(WORKLOAD)
        machine.fetch_to_the_end()
        result["stored_before"] = binsrv.indexed_binlogs()

        # the source restarts its binlog sequence; binlog.000001 is now a new,
        # unrelated file, while the storage still holds the old one
        source.sql("RESET BINARY LOGS AND GTIDS")
        machine.run_workload(WORKLOAD)
        result["fetch_after_reset"] = fetch_once(binsrv)
        result.update(integrity(machine))
    finally:
        source.stop()
    result["ok"] = result.get("reaches_exact_copy", False)
    return result


def scenario_identity(args) -> dict:
    gtid = args.mode == "gtid"
    first = harness.MySQLServer(args.mysql_basedir, args.workdir / "identity-a",
                                args.port, gtid, server_id=1)
    harness.SERVER = first
    harness.BINSRV = binsrv = harness.BinlogServer(
        args.binsrv, args.workdir / "identity-binsrv", args.port, gtid)
    result = {"scenario": "identity"}
    first.start()
    try:
        machine = harness.FetchCrashMachine()
        machine.start_from_scratch()
        machine.run_workload(WORKLOAD)
        machine.fetch_to_the_end()
        result["first_uuid"] = first.sql("SELECT @@GLOBAL.server_uuid").strip()
    finally:
        first.stop()

    # a different server (its own data directory, so a different server_uuid)
    # takes the same host and port, as a promoted replica would
    second = harness.MySQLServer(args.mysql_basedir, args.workdir / "identity-b",
                                 args.port, gtid, server_id=2)
    harness.SERVER = second
    second.start()
    try:
        second.reset()
        result["second_uuid"] = \
            second.sql("SELECT @@GLOBAL.server_uuid").strip()
        machine = new_machine()
        machine.run_workload(WORKLOAD)
        result["fetch_after_identity_change"] = fetch_once(binsrv)
        result.update(integrity(machine))
    finally:
        second.stop()
    result["ok"] = result.get("reaches_exact_copy", False)
    return result


def scenario_purge(args) -> dict:
    gtid = args.mode == "gtid"
    source = harness.MySQLServer(args.mysql_basedir, args.workdir / "purge",
                                 args.port, gtid, server_id=1)
    harness.SERVER = source
    harness.BINSRV = binsrv = harness.BinlogServer(
        args.binsrv, args.workdir / "purge-binsrv", args.port, gtid)
    result = {"scenario": "purge"}
    source.start()
    try:
        machine = harness.FetchCrashMachine()
        machine.start_from_scratch()
        # a few binlogs, then purge the early ones before any fetch
        for _ in range(3):
            machine.run_workload(WORKLOAD)
            source.sql("FLUSH BINARY LOGS")
        names = source.binlog_names()
        source.sql(f"PURGE BINARY LOGS TO '{names[2]}'")
        result["purged_to"] = names[2]
        result["available_binlogs"] = source.binlog_names()
        result["fetch_after_purge"] = fetch_once(binsrv)
        result["stored"] = binsrv.indexed_binlogs()
        # whatever fetch stored must be a valid suffix/prefix of what the
        # source still has; a clean error is also an acceptable outcome
        if result["fetch_after_purge"].get("exit") == 0:
            result.update(integrity(machine))
    finally:
        source.stop()
    # starting from a purged source should give a clear error or a correct
    # copy of what remains, never a corrupt storage
    outcome = result["fetch_after_purge"].get("exit")
    result["ok"] = outcome in (0, 1)
    return result


def scenario_restart(args) -> dict:
    gtid = args.mode == "gtid"
    source = harness.MySQLServer(args.mysql_basedir, args.workdir / "restart",
                                 args.port, gtid, server_id=1)
    harness.SERVER = source
    harness.BINSRV = binsrv = harness.BinlogServer(
        args.binsrv, args.workdir / "restart-binsrv", args.port, gtid)
    binsrv.idle_time = 2
    result = {"scenario": "restart"}
    source.start()
    try:
        machine = harness.FetchCrashMachine()
        machine.start_from_scratch()
        machine.run_workload(BIG_WORKLOAD)
        binsrv.checkpoint_size = "4K"
        binsrv.write_config()
        # pull's stderr is kept: an abort (assertion, sanitizer) leaves
        # nothing in its log file
        stderr_path = args.workdir / "restart-pull.stderr"
        with stderr_path.open("wb") as stderr_file:
            process = subprocess.Popen(
                [str(binsrv.binary), "pull", str(binsrv.config_path)],
                stdout=subprocess.DEVNULL, stderr=stderr_file,
                env=dict(os.environ, AWS_EC2_METADATA_DISABLED="true"))
        try:
            time.sleep(3)
            result["running_before_restart"] = process.poll() is None
            # restart the source while pull is streaming
            source.stop()
            time.sleep(1)
            source.start()
            machine.run_workload(WORKLOAD)
            # give pull time to reconnect (idle_time) and catch up
            deadline = time.monotonic() + 90
            caught_up = False
            while time.monotonic() < deadline:
                try:
                    machine.check_complete_copy()
                    caught_up = True
                    break
                except (harness.Failure, FileNotFoundError):
                    time.sleep(2)
            result["running_after_restart"] = process.poll() is None
            if not result["running_after_restart"]:
                result["pull_exit"] = process.returncode
                result["pull_stderr"] = stderr_path.read_text(
                    errors="replace")[-1500:]
            result["reaches_exact_copy"] = caught_up
            if not caught_up:
                try:
                    machine.check_complete_copy()
                except harness.Failure as failure:
                    result["copy_error"] = str(failure)[:400]
        finally:
            if process.poll() is None:
                process.terminate()
                try:
                    process.wait(timeout=60)
                except subprocess.TimeoutExpired:
                    process.kill()
    finally:
        source.stop()
    result["ok"] = result.get("reaches_exact_copy", False)
    return result


# ---------------------------------------------------------------------------
# gtid_mode: the source walks OFF -> ON -> OFF under traffic
# ---------------------------------------------------------------------------

GTID_MODE_UP = ("OFF_PERMISSIVE", "ON_PERMISSIVE", "ON")
GTID_MODE_DOWN = ("ON_PERMISSIVE", "OFF_PERMISSIVE", "OFF")
GTID_MODE_HOLD_SECONDS = 5
GTID_MODE_WRITERS = 3
GTID_MODE_TABLE = ("CREATE TABLE qa.w (id BIGINT AUTO_INCREMENT PRIMARY "
                   "KEY, marker VARCHAR(64) NOT NULL UNIQUE, payload "
                   "VARBINARY(512))")
GTID_MODE_SETTLE_SECONDS = 90


# the UUID of the explicit GTIDs the 'gtid_mode_mixed' writer commits in
# OFF_PERMISSIVE, as transactions replicated from another GTID source would
FOREIGN_UUID = "f0f0f0f0-0000-4000-8000-0000000000f0"


class Traffic:
    """Writers committing one-row transactions (each a unique marker)
    into qa.w until stopped. With 'mixed', one more writer commits the
    kind of transaction the permissive modes accept besides their own:
    anonymous ones (gtid_next = 'ANONYMOUS') in ON_PERMISSIVE and ones with
    an explicit GTID in OFF_PERMISSIVE, so that both kinds land in the same
    binlog (MySQL rotates the binlog at each gtid_mode change)."""

    def __init__(self, server, writers: int, mixed: bool = False):
        self.server = server
        self.stopping = threading.Event()
        self.errors = []
        self.mode = "OFF"
        self.other_kind = 0
        self.threads = [threading.Thread(target=self._write, args=(writer,),
                                         daemon=True)
                        for writer in range(writers)]
        if mixed:
            self.threads.append(threading.Thread(target=self._write_other,
                                                 daemon=True))

    def _write_other(self):
        number = 0
        while not self.stopping.is_set():
            mode = self.mode
            if mode == "ON_PERMISSIVE":
                kind = "'ANONYMOUS'"
            elif mode == "OFF_PERMISSIVE":
                kind = f"'{FOREIGN_UUID}:{number + 1}'"
            else:
                time.sleep(0.1)
                continue
            try:
                # one transaction per call; the mode may change meanwhile,
                # then the server refuses it
                self.server.sql(
                    f"SET gtid_next = {kind}; INSERT INTO qa.w (marker, "
                    f"payload) VALUES ('x{number}', 'other kind'); "
                    "SET gtid_next = 'AUTOMATIC';")
                number += 1
                self.other_kind += 1
            except RuntimeError:
                if mode == "OFF_PERMISSIVE":
                    number += 1
            time.sleep(0.02)

    def _write(self, writer: int):
        batch = 0
        while not self.stopping.is_set():
            statements = "".join(
                f"INSERT INTO qa.w (marker, payload) VALUES "
                f"('w{writer}-{batch}-{row}', REPEAT('p', "
                f"{40 + (batch * 7 + row) % 400}));" for row in range(10))
            try:
                self.server.sql(statements)
            except RuntimeError as error:
                self.errors.append(str(error).splitlines()[0][:160])
            batch += 1

    def __enter__(self):
        for thread in self.threads:
            thread.start()
        return self

    def __exit__(self, *_):
        self.stopping.set()
        for thread in self.threads:
            thread.join(timeout=60)


def set_gtid_mode(server, value: str) -> dict:
    """SET GLOBAL gtid_mode = value, after the wait the MySQL procedure
    asks for (no ongoing anonymous transactions before ON, no owned GTIDs
    before OFF), retried while the server says it cannot yet."""
    started = time.monotonic()
    last_error = ""
    while time.monotonic() - started < 60:
        try:
            if value == "ON":
                count = server.sql(
                    "SHOW GLOBAL STATUS LIKE "
                    "'Ongoing_anonymous_transaction_count'").split("\t")[-1]
                if count.strip() != "0":
                    time.sleep(0.2)
                    continue
            if value == "OFF" and \
                    server.sql("SELECT @@GLOBAL.gtid_owned").strip():
                time.sleep(0.2)
                continue
            server.sql(f"SET GLOBAL gtid_mode = {value}")
            return {"mode": value, "seconds":
                    round(time.monotonic() - started, 1)}
        except RuntimeError as error:
            last_error = str(error).splitlines()[0][:200]
            time.sleep(0.5)
    raise RuntimeError(f"cannot set gtid_mode = {value}: {last_error}")


def gtid_mode_kinds(server) -> list:
    """For every source binlog: 'name:<anonymous>a/<gtid>g'."""
    kinds = []
    for name in server.binlog_names():
        records = replication.clock_records(server.binlog_path(name)
                                            .read_bytes())
        anonymous = sum(1 for record in records
                        if record[1] == harness.ANONYMOUS_GTID_LOG_EVENT)
        kinds.append(f"{name}:{anonymous}a/{len(records) - anonymous}g")
    return kinds


def source_transaction_kinds(server) -> list:
    """The source's transactions in binlog order, as their GTID or None
    (anonymous)."""
    sequence = []
    for name in server.binlog_names():
        sequence += [record[2] for record in replication.clock_records(
            server.binlog_path(name).read_bytes())]
    return sequence


def gtid_text(gtids: list) -> str:
    """'uuid:1-3:5' of a list of 'uuid:number'."""
    numbers = {}
    for gtid in gtids:
        sid, number = gtid.rsplit(":", 1)
        numbers.setdefault(sid, []).append(int(number))
    parts = []
    for sid, values in sorted(numbers.items()):
        values.sort()
        ranges = []
        start = previous = values[0]
        for value in values[1:] + [None]:
            if value is not None and value == previous + 1:
                previous = value
                continue
            ranges.append(f"{start}-{previous}" if start != previous
                          else f"{start}")
            if value is not None:
                start = previous = value
        parts.append(f"{sid}:{':'.join(ranges)}")
    return ",".join(parts)


def storage_query(binsrv, *arguments: str) -> dict:
    """'list' / 'search_by_*': exit code, status and message."""
    try:
        completed = subprocess.run(
            [str(binsrv.binary), arguments[0], str(binsrv.config_path),
             *arguments[1:]], capture_output=True, timeout=60, check=False,
            env=dict(os.environ, AWS_EC2_METADATA_DISABLED="true"))
    except subprocess.TimeoutExpired:
        return {"exit": "timeout"}
    try:
        answer = json.loads(completed.stdout.decode(errors="replace"))
    except ValueError:
        answer = {}
    entries = answer.get("result")
    return {"exit": completed.returncode, "status": answer.get("status"),
            "entries": len(entries) if isinstance(entries, list) else None,
            "message": str(answer.get("message", ""))[:200] or
            completed.stderr.decode(errors="replace").strip()[-200:]}


def error_lines(binsrv, start_line: int = 0) -> list:
    """The distinct error lines of pull's log after 'start_line'."""
    if not binsrv.log_path.exists():
        return []
    lines = []
    for line in binsrv.log_path.read_text(
            errors="replace").splitlines()[start_line:]:
        if "[  error]" in line or "[  fatal]" in line:
            text = line.split("]", 2)[-1].strip()[:240]
            if text not in lines:
                lines.append(text)
    return lines[:12]


def crashed(code) -> bool:
    """An exit by a signal (an abort, a sanitizer) rather than a clean
    error exit."""
    return code is not None and code not in (0, 1)


def scenario_gtid_mode(args, mixed: bool = False) -> dict:
    gtid = args.mode == "gtid"
    name = "gtid_mode_mixed" if mixed else "gtid_mode"
    work = args.workdir / name
    source = harness.MySQLServer(args.mysql_basedir, work / "source",
                                 args.port, False, server_id=1)
    replica = harness.MySQLServer(args.mysql_basedir, work / "replica",
                                  args.port + 1, gtid, server_id=2)
    harness.SERVER = source
    harness.BINSRV = binsrv = harness.BinlogServer(
        args.binsrv, work / "binsrv", args.port, gtid)
    pull_port = args.port + 2
    stderr_path = work / "pull.stderr"
    result = {"scenario": name}
    problems = []
    pull = None
    pull_exits = []
    source.start()
    replica.start()

    def supervise(step: str):
        """pull keeps running, or it is restarted (as a service manager
        would) after its exit is recorded."""
        nonlocal pull
        if pull is not None and pull.poll() is not None:
            pull_exits.append({"after": step, "exit": pull.returncode,
                               "errors": error_lines(binsrv)[-2:]})
            if len(pull_exits) < 40:
                time.sleep(1)
                pull = replication.start_pull(binsrv, pull_port, stderr_path)

    def hold(step: str, seconds: float):
        deadline = time.monotonic() + seconds
        while time.monotonic() < deadline:
            supervise(step)
            time.sleep(0.5)

    try:
        source.sql("DROP DATABASE IF EXISTS qa; CREATE DATABASE qa; " +
                   GTID_MODE_TABLE)
        source.sql("RESET BINARY LOGS AND GTIDS"
                   if source.version() >= (8, 2, 0) else "RESET MASTER")
        binsrv.reset()
        binsrv.checkpoint_size = "4K"
        stderr_path.unlink(missing_ok=True)
        if not gtid:
            # a replica that takes both kinds of transactions
            replica.sql("SET GLOBAL enforce_gtid_consistency = ON; "
                        "SET GLOBAL gtid_mode = OFF_PERMISSIVE; "
                        "SET GLOBAL gtid_mode = ON_PERMISSIVE;")
        pull = replication.start_pull(binsrv, pull_port, stderr_path)
        # the replica keeps retrying while pull is down (pull exits when
        # the source refuses it, and is restarted)
        replication.replicate_from_pull(
            replica, pull_port, gtid,
            ("SOURCE_AUTO_POSITION=1" if gtid else
             "SOURCE_LOG_FILE='binlog.000001', SOURCE_LOG_POS=4") +
            ", SOURCE_RETRY_COUNT=100000",
            "SET SESSION sql_log_bin = 0; " + GTID_MODE_TABLE)
        steps = []
        with Traffic(source, GTID_MODE_WRITERS, mixed) as traffic:
            hold("OFF", GTID_MODE_HOLD_SECONDS)
            source.sql("SET GLOBAL enforce_gtid_consistency = ON")
            for value in GTID_MODE_UP + GTID_MODE_DOWN:
                traffic.mode = "changing"
                steps.append(set_gtid_mode(source, value))
                traffic.mode = value
                hold(value, GTID_MODE_HOLD_SECONDS)
            source.sql("SET GLOBAL enforce_gtid_consistency = OFF")
        result["steps"] = [f"{step['mode']}({step['seconds']}s)"
                           for step in steps]
        if traffic.errors:
            result["traffic_errors"] = traffic.errors[:3]
        if mixed:
            result["other_kind_transactions"] = traffic.other_kind
        result["source_rows"] = int(source.sql(
            "SELECT COUNT(*) FROM qa.w").strip())
        kinds = gtid_mode_kinds(source)
        result["source_binlogs"] = len(kinds)
        # binlogs holding both kinds of transactions
        result["mixed_source_binlogs"] = [
            kind for kind in kinds
            if all(int(count[:-1]) for count in
                   kind.split(":")[1].split("/"))]

        sequence = source_transaction_kinds(source)
        source_gtids = [gtid_value for gtid_value in sequence if gtid_value]
        result["source_transactions"] = {
            "anonymous": sequence.count(None), "gtid": len(source_gtids)}

        # let pull settle: a complete copy (position mode) or a stored
        # transaction count that stays the same
        machine = new_machine()
        deadline = time.monotonic() + GTID_MODE_SETTLE_SECONDS
        last_count, stable_since = -1, time.monotonic()
        while time.monotonic() < deadline:
            supervise("settle")
            if not gtid:
                try:
                    machine.check_complete_copy()
                    break
                except (harness.Failure, FileNotFoundError):
                    pass
            else:
                count = sum(len(replication.clock_records(data)) for _, data
                            in replication.stored_files(binsrv))
                if count != last_count:
                    last_count, stable_since = count, time.monotonic()
                elif time.monotonic() - stable_since > 10:
                    break
            time.sleep(2)

        # what pull stored
        stored = replication.stored_files(binsrv)
        stored_keys = []
        for _, data in stored:
            stored_keys += [record[2] for record in
                            replication.clock_records(data)]
        result["stored_transactions"] = {
            "anonymous": stored_keys.count(None),
            "gtid": sum(1 for key in stored_keys if key)}
        if not gtid:
            try:
                machine.check_complete_copy()
                result["storage_exact_copy"] = True
            except (harness.Failure, FileNotFoundError) as failure:
                result["storage_exact_copy"] = False
                problems.append(f"storage: {str(failure)[:300]}")
        else:
            stored_gtids = [key for key in stored_keys if key]
            if len(set(stored_gtids)) != len(stored_gtids):
                problems.append("a GTID is stored twice")
            if None in stored_keys:
                problems.append("an anonymous transaction is stored in a "
                                "GTID-mode storage")
            if stored_gtids != source_gtids[:len(stored_gtids)]:
                problems.append("the stored GTIDs are not the source's "
                                "first GTID transactions in order")
            elif stored_gtids:
                first = sequence.index(stored_gtids[0])
                last = sequence.index(stored_gtids[-1])
                skipped = sequence[first:last + 1].count(None)
                if skipped:
                    problems.append(
                        f"{skipped} anonymous transaction(s) between the "
                        "stored GTID transactions were skipped silently")
            result["stored_all_gtid_transactions"] = \
                len(stored_gtids) == len(source_gtids)
        result["clocks"] = {
            key: value for key, value in replication.check_clocks(
                stored, [(name, source.binlog_path(name).read_bytes())
                         for name in source.binlog_names()], gtid).items()
            if key in ("transactions", "problem_count", "problems")}
        if result["clocks"]["problem_count"]:
            problems.append(f"logical clocks: "
                            f"{result['clocks']['problems'][0]}")

        # the replica of pull (attached all along)
        expected_rows = (result["source_rows"] if not gtid else
                         result["stored_transactions"]["gtid"])
        deadline = time.monotonic() + 120
        replica_rows = -1
        while time.monotonic() < deadline:
            supervise("replica")
            replica_rows = int(replica.sql(
                "SELECT COUNT(*) FROM qa.w").strip())
            if replica_rows == expected_rows or \
                    replication.applier_errors(replica):
                break
            time.sleep(2)
        result["replica"] = {
            "rows": replica_rows, "expected_rows": expected_rows,
            "applier_errors": replication.applier_errors(replica),
            "io_thread": replica.sql(
                "SELECT SERVICE_STATE, LAST_ERROR_NUMBER, "
                "LAST_ERROR_MESSAGE FROM "
                "performance_schema.replication_connection_status"
            ).strip().split("\t")[:3]}
        if replica_rows != expected_rows:
            problems.append(f"the replica has {replica_rows} rows, "
                            f"{expected_rows} expected")
        elif not gtid or result.get("stored_all_gtid_transactions"):
            same = replica.sql("CHECKSUM TABLE qa.w").split("\t")[-1] == \
                source.sql("CHECKSUM TABLE qa.w").split("\t")[-1]
            result["replica"]["same_data"] = same
            if not same:
                problems.append("the replica's qa.w differs from the "
                                "source's")
        if result["replica"]["applier_errors"]:
            problems.append(f"replica applier errors: "
                            f"{result['replica']['applier_errors'][:2]}")
        replica.sql("STOP REPLICA")

        # stop pull; then the storage must still open and answer
        if pull is not None and pull.poll() is None:
            pull.terminate()
            pull.wait(timeout=60)
            pull_exits.append({"after": "terminate",
                               "exit": pull.returncode})
        pull = None
        result["list"] = storage_query(binsrv, "list")
        result["search_by_timestamp"] = storage_query(
            binsrv, "search_by_timestamp",
            time.strftime("%Y-%m-%dT%H:%M:%S", time.gmtime(time.time() +
                                                           3600)))
        stored_gtids = [key for key in stored_keys if key]
        if gtid and stored_gtids:
            result["search_by_gtid_set"] = storage_query(
                binsrv, "search_by_gtid_set", gtid_text(stored_gtids))
        if result["list"].get("exit") != 0 or \
                result["list"].get("status") != "success":
            problems.append(f"list: {result['list']}")
        if stored_keys:
            for key in ("search_by_timestamp", "search_by_gtid_set"):
                if key in result and (result[key].get("exit") != 0 or
                                      result[key].get("status") !=
                                      "success"):
                    problems.append(f"{key}: {result[key]}")
        result["fetch_after_walk"] = fetch_once(binsrv)
        if crashed(result["fetch_after_walk"].get("exit")):
            problems.append(f"fetch after the walk exited with "
                            f"{result['fetch_after_walk'].get('exit')}")
    except Exception as error:  # a crashing case is itself a result
        problems.append(f"{type(error).__name__}: {str(error)[:300]}")
    finally:
        if pull is not None and pull.poll() is None:
            pull.terminate()
            try:
                pull.wait(timeout=60)
            except subprocess.TimeoutExpired:
                pull.kill()
        source.stop()
        replica.stop()
    result["pull_restarts"] = len([entry for entry in pull_exits
                                   if entry["after"] != "terminate"])
    result["pull_exits"] = pull_exits[:6]
    result["pull_errors"] = error_lines(binsrv)
    crashes = [entry for entry in pull_exits if crashed(entry["exit"])]
    if crashes:
        problems.append(f"pull exited with {crashes[0]['exit']} after "
                        f"{crashes[0]['after']}")
    if stderr_path.exists():
        text = stderr_path.read_text(errors="replace")
        if "Assertion" in text or "Sanitizer" in text or \
                "terminate called" in text:
            problems.append("pull aborted: " + text.strip()[-300:])
    # in GTID mode a storage without every GTID transaction is only
    # acceptable when pull said why (a refusal, not a silent stop)
    if gtid and not result.get("stored_all_gtid_transactions", True) and \
            not result["pull_errors"]:
        problems.append("not every GTID transaction is stored and pull "
                        "logged no error")
    result["problems"] = problems
    if problems:
        result["copy_error"] = "; ".join(problems)[:400]
    result["ok"] = not problems
    return result


SCENARIOS = {"reset": scenario_reset, "identity": scenario_identity,
             "purge": scenario_purge, "restart": scenario_restart,
             "gtid_mode": scenario_gtid_mode,
             "gtid_mode_mixed": lambda args: scenario_gtid_mode(args, True)}


def main():
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    parser.add_argument("--mysql-basedir", type=Path, required=True)
    parser.add_argument("--binsrv", type=Path, required=True)
    parser.add_argument("--workdir", type=Path, required=True)
    parser.add_argument("--port", type=int, default=23460)
    parser.add_argument("--mode", choices=["gtid", "position"],
                        default="position")
    parser.add_argument("--scenarios", default="reset,identity,purge,restart")
    args = parser.parse_args()
    args.mysql_basedir = args.mysql_basedir.expanduser()
    args.binsrv = args.binsrv.expanduser()
    args.workdir.mkdir(parents=True, exist_ok=True)

    ok = True
    for name in args.scenarios.split(","):
        try:
            result = SCENARIOS[name](args)
        except Exception as error:  # a scenario crashing is itself a result
            result = {"scenario": name, "ok": False,
                      "exception": f"{type(error).__name__}: {error}"[:400]}
        print(json.dumps(result), flush=True)
        ok = ok and result.get("ok", False)
    return 0 if ok else 1


if __name__ == "__main__":
    sys.exit(main())
