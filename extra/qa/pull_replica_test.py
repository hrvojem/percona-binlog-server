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

"""Replicates from 'binlog_server pull' with a real MySQL replica.

A source MySQL server gets a workload, 'binlog_server pull' streams it into
its storage and serves it on its replication source port, and a second MySQL
server is set up as a replica of 'pull' (CHANGE REPLICATION SOURCE TO ...,
START REPLICA), in position mode (from the first binlog, position 4) and in
GTID auto-position mode. The replica's data must become identical to the
source's within a timeout. When it does not, the replica's I/O thread error
and the statements 'pull' rejected are reported.

With '--cases mts' (or 'basic,mts') the replica is multi-threaded instead
('<mode>/mts<workers>-<ordered|unordered>': replica_parallel_workers 4 and
16, replica_preserve_commit_order ON and OFF; '--mts-configs' narrows it).
The source tracks dependencies by WRITESET, and many sessions run a mix of
independent and conflicting transactions (hot rows, FK parent / child,
unique keys), interleaved DDL and large transactions, over many source
binlogs and, in GTID mode, many rewritten ones. While they run, 'pull' is
stopped (SIGTERM) and killed (SIGKILL) and restarted, and its connection to
the source is killed on the source (so 'pull' reconnects mid-stream). Each
case passes when
  - the live replica ends with the source's data (CHECKSUM TABLE of every
    table and the column lists) and no applier (coordinator / worker) error,
  - the storage is a complete copy of the source (byte for byte in position
    mode, the same transactions in the same order in GTID mode),
  - in every stored binlog the logical clocks are valid: last_committed <
    sequence_number, sequence numbers strictly increasing, no transaction
    stored twice, and no transaction is declared independent of a
    transaction the source did not declare it independent of (the first
    transaction the stored last_committed lets run in parallel with it must
    be in the same source binlog, after the source's last_committed),
  - a second replica run from scratch over the complete storage (a replay,
    where wrong clocks bite hardest) also ends with the source's data and
    no applier error.

Uses the helpers of fetch_crash_test.py. Example:

  PYTHONPATH=~/ws/qa/pylib python3 pull_replica_test.py \\
    --mysql-basedir ~/ws/dist/mysql-8.4.8-linux-glibc2.28-x86_64-minimal \\
    --binsrv ~/ws/percona-binlog-server-build-debug_gcc14/binlog_server \\
    --workdir ~/ws/qa/pull-replica
"""

import argparse
import json
import os
import random
import re
import struct
import subprocess
import sys
import threading
import time
import uuid as uuid_module
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

import fetch_crash_test as harness  # noqa: E402

PULL_USER = "rpl"
PULL_PASSWORD = "password"
# the sample key of the MTR suite
AUTH_RSA_PRIVATE_KEY = (Path(__file__).resolve().parents[2] / "mtr" /
                        "binlog_streaming" / "std_data" /
                        "caching_sha2_rsa_priv.pem")
WORKLOAD = [{"rows": [3000, 150_000], "ddl": False},
            {"rows": [500], "ddl": True}]
CATCH_UP_SECONDS = 60


def checksum(server) -> str:
    try:
        return server.sql("SELECT COUNT(*), COALESCE(SUM(CRC32(payload)), 0) "
                          "FROM qa.t").strip()
    except RuntimeError as error:
        return f"error: {str(error).splitlines()[0][:120]}"


def start_pull(binsrv, pull_port: int,
               stderr_path: "Path | None" = None) -> subprocess.Popen:
    """Starts 'binlog_server pull' with its replication source listener on
    'pull_port' (debug log level) and gives it time to start listening;
    its standard error is appended to 'stderr_path' if given."""
    binsrv.write_config()
    config = json.loads(binsrv.config_path.read_text())
    config["logger"]["level"] = "debug"
    config["replication_source"] = {
        "port": pull_port, "server_id": 142,
        "server_uuid": "00000000-0000-0000-0000-00000000008e",
        "read_timeout": 60, "write_timeout": 60,
        "require_secure_transport": False,
        # the listener always does caching_sha2_password full
        # authentication, which over a non-TLS connection needs its RSA
        # key (PBS-33 / PBS-34); the replica uses GET_SOURCE_PUBLIC_KEY
        "auth_rsa_private_key": str(AUTH_RSA_PRIVATE_KEY),
        "authentication": {"user": PULL_USER, "password": PULL_PASSWORD,
                           "plugin": "caching_sha2_password"}}
    binsrv.config_path.write_text(json.dumps(config, indent=2))
    stderr = subprocess.DEVNULL
    if stderr_path is not None:
        stderr = stderr_path.open("ab")
    pull = subprocess.Popen(
        [str(binsrv.binary), "pull", str(binsrv.config_path)],
        stdout=subprocess.DEVNULL, stderr=stderr,
        env=dict(os.environ, AWS_EC2_METADATA_DISABLED="true"))
    if stderr_path is not None:
        stderr.close()
    time.sleep(3)
    return pull


def replicate_from_pull(replica, pull_port: int, gtid_mode: bool,
                        start: str, prepare: str = "",
                        source_ssl: bool = False) -> None:
    """Points 'replica' at the listener of 'pull' and starts replication;
    'start' holds the starting-point options of CHANGE REPLICATION SOURCE TO
    (and any other options to add), 'prepare' any statements to run on the
    reset replica first (such as giving it GTIDs), 'source_ssl' whether it
    connects over TLS (pull needs an 'ssl' section then)."""
    # the source creates the 'qa' database before resetting its binary
    # logs (see fetch_crash_test.Server), so the schema is not in any
    # binlog: the replica starts from an empty 'qa' of its own
    replica.sql("STOP REPLICA; RESET REPLICA ALL; "
                "DROP DATABASE IF EXISTS qa; CREATE DATABASE qa;")
    if gtid_mode:
        replica.sql("RESET BINARY LOGS AND GTIDS"
                    if replica.version() >= (8, 2, 0) else "RESET MASTER")
    if prepare:
        replica.sql(prepare)
    replica.sql(
        f"CHANGE REPLICATION SOURCE TO SOURCE_HOST='127.0.0.1', "
        f"SOURCE_PORT={pull_port}, SOURCE_USER='{PULL_USER}', "
        f"SOURCE_PASSWORD='{PULL_PASSWORD}', GET_SOURCE_PUBLIC_KEY=1, "
        f"SOURCE_SSL={1 if source_ssl else 0}, "
        f"SOURCE_CONNECT_RETRY=2, {start}; START REPLICA;")


def run_case(args, gtid_mode: bool) -> dict:
    mode = "gtid" if gtid_mode else "position"
    work = args.workdir / mode
    source = harness.MySQLServer(args.mysql_basedir, work / "source",
                                 args.port, gtid_mode, server_id=1)
    replica = harness.MySQLServer(args.mysql_basedir, work / "replica",
                                  args.port + 1, gtid_mode, server_id=2)
    harness.SERVER = source
    harness.BINSRV = binsrv = harness.BinlogServer(
        args.binsrv, work / "binsrv", args.port, gtid_mode)
    binsrv.checkpoint_size = "1"
    pull_port = args.port + 2
    result = {"mode": mode}
    pull = None
    source.start()
    replica.start()
    try:
        machine = harness.FetchCrashMachine()
        machine.start_from_scratch()
        machine.run_workload(WORKLOAD)
        pull = start_pull(binsrv, pull_port)
        start = ("SOURCE_AUTO_POSITION=1" if gtid_mode else
                 f"SOURCE_LOG_FILE='{source.binlog_names()[0]}', "
                 "SOURCE_LOG_POS=4")
        replicate_from_pull(replica, pull_port, gtid_mode, start)

        expected = checksum(source)
        deadline = time.monotonic() + CATCH_UP_SECONDS
        actual = checksum(replica)
        while actual != expected and time.monotonic() < deadline:
            time.sleep(2)
            actual = checksum(replica)
        result["source"] = expected
        result["replica"] = actual
        result["replicated"] = actual == expected
        if not result["replicated"]:
            status = replica.sql(
                "SELECT SERVICE_STATE, LAST_ERROR_NUMBER, LAST_ERROR_MESSAGE "
                "FROM performance_schema.replication_connection_status"
            ).strip().split("\t")
            result["replica_io_thread"] = status
            log = binsrv.log_path.read_text(errors="replace").splitlines()
            rejected = []
            for index, line in enumerate(log):
                # since PBS-118 a query is one line, 'net    : parsed
                # "<command>" client command from <peer>: <statement>';
                # before it the statement had a line of its own
                single = re.search(r'net    : parsed "[^"]*" client command '
                                   r'from \S+?: (.*)$', line)
                if single or "statement       :" in line:
                    statement = (single.group(1) if single else
                                 line.split("statement       :", 1)[1]).strip()
                    following = " ".join(log[index + 1:index + 4])
                    if "syntax error" in following and \
                            statement not in rejected:
                        rejected.append(statement)
                if "unknown command" in line and \
                        "unknown command" not in rejected:
                    rejected.append("unknown command")
            result["rejected_by_pull"] = rejected
        replica.sql("STOP REPLICA")
    finally:
        if pull is not None:
            pull.terminate()
            pull.wait(timeout=60)
        source.stop()
        replica.stop()
    return result


# ---------------------------------------------------------------------------
# multi-threaded replica (the 'mts' cases)
# ---------------------------------------------------------------------------

MTS_CONFIGS = "4:on,4:off,16:on,16:off"
MTS_SESSIONS = 12
MTS_ITERATIONS = 60
MTS_ROUNDS = ("pull_sigterm", "source_kill_dump", "pull_sigkill")
MTS_CATCH_UP_SECONDS = 300
MTS_STORED_SECONDS = 120


def mts_schema(sessions: int) -> str:
    """The tables of the workload, created after the source's binary logs
    were reset (so they are in the binlogs; 'qa.t' is created by reset())."""
    statements = [
        "CREATE TABLE qa.hot (id INT PRIMARY KEY, v BIGINT NOT NULL)",
        "INSERT INTO qa.hot VALUES " +
        ", ".join(f"({row}, 0)" for row in range(1, 9)),
        "CREATE TABLE qa.parent (id INT PRIMARY KEY, name VARCHAR(64))",
        "INSERT INTO qa.parent VALUES " +
        ", ".join(f"({row}, 'shared')" for row in range(1, 5)),
        "CREATE TABLE qa.child (id INT AUTO_INCREMENT PRIMARY KEY, "
        "parent_id INT NOT NULL, payload VARCHAR(255), FOREIGN KEY "
        "(parent_id) REFERENCES qa.parent (id) ON DELETE CASCADE)",
        "CREATE TABLE qa.uk (id INT AUTO_INCREMENT PRIMARY KEY, "
        "k INT NOT NULL, v INT NOT NULL, UNIQUE KEY (k))"]
    statements += [f"CREATE TABLE qa.s{session} (id INT AUTO_INCREMENT "
                   "PRIMARY KEY, v INT NOT NULL, payload BLOB)"
                   for session in range(sessions)]
    return ";\n".join(statements) + ";"


def mts_session_script(session: int, round_number: int, iterations: int,
                       seed: int) -> str:
    """One session's transactions: a random mix of independent rows, hot
    rows, FK parent / child rows (own and shared parents, cascading
    deletes), unique-key collisions and replacements, large transactions;
    session 0 also runs DDL, on its own and on shared tables."""
    rng = random.Random(f"{seed}/{round_number}/{session}")
    kinds = ["own", "hot", "fk", "fk_delete", "uk", "uk_swap", "multi",
             "large"]
    weights = [30, 15, 15, 5, 12, 8, 10, 2]
    lines = []
    for iteration in range(iterations):
        tag = f"{round_number}-{session}-{iteration}"
        parent = 1000 + round_number * 1_000_000 + session * 10_000 + \
            iteration
        if session == 0 and iteration % 12 == 6:
            ddl = [f"ALTER TABLE qa.s0 ADD COLUMN c{round_number}_{iteration}"
                   f" INT NOT NULL DEFAULT {iteration}",
                   f"CREATE TABLE qa.ddl{round_number}_{iteration} (id INT "
                   f"PRIMARY KEY, v INT); INSERT INTO "
                   f"qa.ddl{round_number}_{iteration} VALUES (1, {iteration})",
                   f"ALTER TABLE qa.uk ADD INDEX iv{round_number}_{iteration}"
                   " (v)",
                   f"ALTER TABLE qa.hot ADD COLUMN h{round_number}_{iteration}"
                   " INT NULL"]
            lines.append(ddl[(iteration // 12) % len(ddl)] + ";")
            if (iteration // 12) % len(ddl) == 2:
                lines.append(f"DROP TABLE IF EXISTS "
                             f"qa.ddl{round_number}_{iteration - 12};")
        kind = rng.choices(kinds, weights)[0]
        if kind == "own":
            lines.append(
                f"BEGIN; INSERT INTO qa.s{session} (v, payload) VALUES "
                f"({iteration}, REPEAT('o', {rng.randint(10, 3000)})); "
                f"UPDATE qa.s{session} SET v = v + 1 WHERE id = "
                f"{rng.randint(1, iteration + 1)}; COMMIT;")
        elif kind == "hot":
            first, second = sorted(rng.sample(range(1, 9), 2))
            lines.append(f"BEGIN; UPDATE qa.hot SET v = v + {session + 1} "
                         f"WHERE id = {first}; UPDATE qa.hot SET v = v * 3 % "
                         f"1000003 WHERE id = {second}; COMMIT;")
        elif kind == "fk":
            shared = rng.randint(1, 4)
            lines.append(
                f"BEGIN; INSERT INTO qa.parent VALUES ({parent}, '{tag}'); "
                f"INSERT INTO qa.child (parent_id, payload) VALUES "
                f"({parent}, 'own {tag}'), ({parent}, 'own2 {tag}'), "
                f"({shared}, 'shared {tag}'); COMMIT;")
        elif kind == "fk_delete":
            victim = parent - rng.randint(1, 10)
            lines.append(f"DELETE FROM qa.parent WHERE id = {victim};")
        elif kind == "uk":
            lines.append(f"INSERT INTO qa.uk (k, v) VALUES "
                         f"({rng.randint(0, 63)}, 1) ON DUPLICATE KEY "
                         f"UPDATE v = v + 1;")
        elif kind == "uk_swap":
            key = rng.randint(0, 63)
            lines.append(f"BEGIN; DELETE FROM qa.uk WHERE k = {key}; "
                         f"INSERT INTO qa.uk (k, v) VALUES ({key}, "
                         f"{session * 1000 + iteration}); COMMIT;")
        elif kind == "multi":
            rows = ", ".join(f"(REPEAT('m', {rng.randint(1, 400)}))"
                             for _ in range(rng.randint(5, 40)))
            lines.append(f"BEGIN; INSERT INTO qa.t (payload) VALUES {rows}; "
                         f"UPDATE qa.s{session} SET v = v - 1 LIMIT 3; "
                         f"COMMIT;")
        else:
            lines.append(f"BEGIN; INSERT INTO qa.t (payload) VALUES "
                         f"(REPEAT('L', {rng.randint(200_000, 900_000)})), "
                         f"(REPEAT('l', {rng.randint(1000, 90_000)})); "
                         f"COMMIT;")
    return "\n".join(lines) + "\n"


def run_sessions(server, scripts: list) -> list:
    """Starts one 'mysql --force' client per script (errors such as
    deadlocks are part of the workload: the source keeps whatever
    committed); returns the client processes."""
    processes = []
    for script in scripts:
        process = subprocess.Popen(
            [str(server.basedir / "bin" / "mysql"), "--no-defaults",
             f"--socket={server.socket}", "-uroot", "--force",
             "--max-allowed-packet=64M"],
            stdin=subprocess.PIPE, stdout=subprocess.DEVNULL,
            stderr=subprocess.PIPE)
        # each script is written by a thread of its own, so no client
        # waits for another one's pipe
        threading.Thread(target=process.communicate,
                         args=(script.encode(),), daemon=True).start()
        processes.append(process)
    return processes


def table_states(server) -> dict:
    """CHECKSUM TABLE and the column list of every table of 'qa'."""
    try:
        names = [row for row in server.sql(
            "SELECT TABLE_NAME FROM information_schema.TABLES WHERE "
            "TABLE_SCHEMA = 'qa' ORDER BY TABLE_NAME").split("\n") if row]
        states = {}
        for name in names:
            columns = server.sql(
                "SELECT GROUP_CONCAT(COLUMN_NAME, ' ', COLUMN_TYPE ORDER BY "
                "ORDINAL_POSITION) FROM information_schema.COLUMNS WHERE "
                f"TABLE_SCHEMA = 'qa' AND TABLE_NAME = '{name}'").strip()
            checksum_value = server.sql(
                f"CHECKSUM TABLE qa.{name}").split("\t")[-1].strip()
            states[name] = f"{checksum_value} [{columns}]"
        return states
    except RuntimeError as error:
        return {"error": str(error).splitlines()[0][:160]}


def state_differences(source: dict, replica: dict) -> list:
    return sorted(name for name in set(source) | set(replica)
                  if source.get(name) != replica.get(name))


def applier_errors(replica) -> list:
    """The non-zero last errors of the applier coordinator and workers."""
    rows = replica.sql(
        "SELECT 'coordinator', LAST_ERROR_NUMBER, LAST_ERROR_MESSAGE FROM "
        "performance_schema.replication_applier_status_by_coordinator "
        "WHERE LAST_ERROR_NUMBER <> 0 UNION ALL SELECT CONCAT('worker ', "
        "WORKER_ID), LAST_ERROR_NUMBER, LAST_ERROR_MESSAGE FROM "
        "performance_schema.replication_applier_status_by_worker WHERE "
        "LAST_ERROR_NUMBER <> 0")
    return [row[:300] for row in rows.split("\n") if row][:8]


def wait_for_replica(source_state: dict, replica, seconds: int) -> dict:
    """Waits until the replica's tables equal 'source_state' (the source
    is idle by then), or for 'seconds', or until the applier fails."""
    started = time.monotonic()
    state = table_states(replica)
    while state != source_state and \
            time.monotonic() - started < seconds:
        if applier_errors(replica):
            break
        time.sleep(3)
        state = table_states(replica)
    errors = applier_errors(replica)
    workers = replica.sql(
        "SELECT COUNT(*) FROM "
        "performance_schema.replication_applier_status_by_worker").strip()
    result = {"same_data": state == source_state,
              "seconds": round(time.monotonic() - started, 1),
              "workers": int(workers or 0), "applier_errors": errors}
    if state != source_state:
        result["differing_tables"] = state_differences(source_state,
                                                       state)[:10]
        receiver = replica.sql(
            "SELECT SERVICE_STATE, LAST_ERROR_NUMBER, LAST_ERROR_MESSAGE "
            "FROM performance_schema.replication_connection_status"
        ).strip().split("\t")
        result["replica_io_thread"] = receiver
    return result


def clock_records(data: bytes) -> list:
    """(offset, type code, GTID or None, last_committed, sequence_number)
    of each transaction of a binlog; the logical clock is None when the
    event has none (or is a GTID_TAGGED_LOG event, not decoded here)."""
    records = []
    for offset, code, size in harness.parse_events(data):
        if code not in harness.TRANSACTION_START_EVENTS:
            continue
        body = data[offset + harness.COMMON_HEADER_SIZE:offset + size]
        last_committed = sequence_number = gtid = None
        if code != harness.GTID_TAGGED_LOG_EVENT and len(body) >= 42 and \
                body[25] == 2:
            last_committed, sequence_number = struct.unpack_from(
                "<qq", body, 26)
            if code == harness.GTID_LOG_EVENT:
                gtid = (f"{uuid_module.UUID(bytes=bytes(body[1:17]))}:"
                        f"{struct.unpack_from('<q', body, 17)[0]}")
        records.append((offset, code, gtid, last_committed, sequence_number))
    return records


def stored_files(binsrv) -> list:
    """(name, data up to the metadata size) of every indexed binlog."""
    files = []
    for name in binsrv.indexed_binlogs():
        data = (binsrv.storage / name).read_bytes()
        metadata = binsrv.storage / (name + ".json")
        if metadata.exists():
            data = data[:json.loads(metadata.read_text())["size"]]
        files.append((name, data))
    return files


def check_clocks(stored: list, source: list, by_gtid: bool) -> dict:
    """The logical clocks of the stored binlogs against the source's.
    Transactions are matched by GTID ('by_gtid') or by binlog name and
    offset (position mode, where the stored files are the source's)."""
    problems = []
    origin = {}
    source_widths = []
    for name, data in source:
        for offset, code, gtid, last, sequence in clock_records(data):
            origin[gtid if by_gtid else (name, offset)] = (name, last,
                                                          sequence)
            if last is not None:
                source_widths.append(sequence - last)
    seen = set()
    widths = []
    checked = 0
    for name, data in stored:
        records = clock_records(data)
        by_sequence = {}
        previous = 0
        for offset, code, gtid, last, sequence in records:
            key = gtid if by_gtid else (name, offset)
            if last is None:
                problems.append(f"{name}@{offset}: no logical clock "
                                f"(event type {code})")
                continue
            if not 0 <= last < sequence:
                problems.append(f"{name}@{offset} {key}: last_committed "
                                f"{last} not below sequence_number "
                                f"{sequence}")
            if sequence <= previous:
                problems.append(f"{name}@{offset} {key}: sequence_number "
                                f"{sequence} after {previous}")
            previous = max(previous, sequence)
            if key in seen:
                problems.append(f"{name}@{offset}: {key} stored twice")
            seen.add(key)
            by_sequence[sequence] = key
            widths.append(sequence - last)
        for offset, code, gtid, last, sequence in records:
            key = gtid if by_gtid else (name, offset)
            if last is None or last + 1 >= sequence:
                continue
            if key not in origin:
                problems.append(f"{name}@{offset}: {key} is not in the "
                                "source's binlogs")
                continue
            # the first transaction the stored clock lets run in parallel
            # with this one; the ones after it up to this one follow it in
            # commit order, so it is the only one to check
            earlier = [number for number in by_sequence
                       if last < number < sequence]
            if not earlier:
                continue
            other = by_sequence[min(earlier)]
            checked += 1
            mine, theirs = origin[key], origin.get(other)
            if theirs is None or theirs[0] != mine[0] or \
                    theirs[2] is None or mine[1] is None or \
                    theirs[2] <= mine[1]:
                problems.append(
                    f"{name}@{offset}: {key} (stored last_committed {last}, "
                    f"sequence_number {sequence}) may run in parallel with "
                    f"{other} (stored sequence_number {min(earlier)}), but "
                    f"on the source it is {mine} and that one {theirs}")
    missing = [key for key in origin if key not in seen]
    return {"transactions": len(seen), "source_transactions": len(origin),
            "missing": len(missing),
            "independence_claims_checked": checked,
            "mean_window": round(sum(widths) / max(len(widths), 1), 2),
            "source_mean_window": round(sum(source_widths) /
                                        max(len(source_widths), 1), 2),
            "problems": problems[:10], "problem_count": len(problems)}


def kill_dump_threads(source) -> int:
    """KILLs every binlog dump connection on the source (pull's)."""
    killed = 0
    for row in source.sql("SHOW PROCESSLIST").split("\n"):
        fields = row.split("\t")
        if len(fields) > 4 and fields[4].startswith("Binlog Dump"):
            try:
                source.sql(f"KILL {fields[0]}")
                killed += 1
            except RuntimeError:
                pass
    return killed


def run_mts_case(args, gtid_mode: bool, workers: int,
                 ordered: bool) -> dict:
    mode = "gtid" if gtid_mode else "position"
    name = f"mts{workers}-{'ordered' if ordered else 'unordered'}"
    work = args.workdir / f"{mode}-{name}"
    source = harness.MySQLServer(args.mysql_basedir, work / "source",
                                 args.port, gtid_mode, server_id=1)
    replica = harness.MySQLServer(args.mysql_basedir, work / "replica",
                                  args.port + 1, gtid_mode, server_id=2)
    harness.SERVER = source
    harness.BINSRV = binsrv = harness.BinlogServer(
        args.binsrv, work / "binsrv", args.port, gtid_mode)
    pull_port = args.port + 2
    stderr_path = work / "pull.stderr"
    result = {"mode": f"{mode}/{name}"}
    problems = []
    pull = None
    source.start()
    replica.start()
    try:
        machine = harness.FetchCrashMachine()
        machine.start_from_scratch()
        binsrv.checkpoint_size = "4K"
        stderr_path.unlink(missing_ok=True)
        # MySQL 8.0 tracks dependencies by COMMIT_ORDER unless told; 8.4
        # and later always use WRITESET (the variable is gone)
        try:
            source.sql("SET GLOBAL binlog_transaction_dependency_tracking "
                       "= 'WRITESET'")
        except RuntimeError:
            pass
        source.sql(mts_schema(MTS_SESSIONS))
        pull = start_pull(binsrv, pull_port, stderr_path)
        start = ("SOURCE_AUTO_POSITION=1" if gtid_mode else
                 f"SOURCE_LOG_FILE='{source.binlog_names()[0]}', "
                 "SOURCE_LOG_POS=4")
        settings = (f"SET GLOBAL replica_parallel_workers = {workers}; "
                    f"SET GLOBAL replica_preserve_commit_order = "
                    f"{'ON' if ordered else 'OFF'};")
        replicate_from_pull(replica, pull_port, gtid_mode, start, settings)

        pull_exits = []
        for round_number, disruption in enumerate(MTS_ROUNDS):
            clients = run_sessions(source, [
                mts_session_script(session, round_number, MTS_ITERATIONS,
                                   args.seed)
                for session in range(MTS_SESSIONS)])
            time.sleep(2)
            source.sql("FLUSH BINARY LOGS")
            if pull.poll() is not None:
                pull_exits.append(pull.returncode)
            if disruption == "pull_sigterm":
                pull.terminate()
                pull.wait(timeout=60)
                pull_exits.append(pull.returncode)
                pull = start_pull(binsrv, pull_port, stderr_path)
            elif disruption == "pull_sigkill":
                pull.kill()
                pull.wait(timeout=60)
                pull = start_pull(binsrv, pull_port, stderr_path)
            else:
                result["killed_dump_threads"] = kill_dump_threads(source)
            for client in clients:
                client.wait(timeout=600)
            source.sql("FLUSH BINARY LOGS")
        # a graceful stop must exit 0; anything else (an abort, a sanitizer
        # report) is a failure of its own
        unexpected = [code for code in pull_exits if code != 0]
        if unexpected:
            problems.append(f"pull exited with {unexpected}")
        result["source_binlogs"] = len(source.binlog_names())
        result["transactions"] = int(source.sql(
            "SELECT COUNT(*) FROM qa.t").strip() or 0)

        source_state = table_states(source)
        live = wait_for_replica(source_state, replica, MTS_CATCH_UP_SECONDS)
        result["live"] = live
        if not live["same_data"]:
            problems.append("the live replica did not reach the source's "
                            f"data: {live.get('differing_tables')}")
        if live["applier_errors"]:
            problems.append(f"live applier errors: {live['applier_errors']}")
        if live["workers"] != workers:
            problems.append(f"the live replica runs {live['workers']} "
                            f"workers, not {workers}")
        replica.sql("STOP REPLICA")

        # the storage: complete, and its logical clocks
        deadline = time.monotonic() + MTS_STORED_SECONDS
        while True:
            try:
                machine.check_complete_copy()
                result["storage_complete"] = True
                break
            except (harness.Failure, FileNotFoundError) as failure:
                if time.monotonic() > deadline:
                    result["storage_complete"] = False
                    problems.append(f"storage: {str(failure)[:300]}")
                    break
                time.sleep(2)
        clocks = check_clocks(
            stored_files(binsrv),
            [(name, source.binlog_path(name).read_bytes())
             for name in source.binlog_names()], gtid_mode)
        result["clocks"] = clocks
        if clocks["problem_count"]:
            problems.append(f"{clocks['problem_count']} logical clock "
                            f"problem(s): {clocks['problems'][0]}")

        # replay: a replica from scratch over the complete storage
        replicate_from_pull(replica, pull_port, gtid_mode, start, settings)
        replay = wait_for_replica(source_state, replica,
                                  MTS_CATCH_UP_SECONDS)
        result["replay"] = replay
        if not replay["same_data"]:
            problems.append("the replay replica did not reach the source's "
                            f"data: {replay.get('differing_tables')}")
        if replay["applier_errors"]:
            problems.append(f"replay applier errors: "
                            f"{replay['applier_errors']}")
        replica.sql("STOP REPLICA")
    except Exception as error:  # a crashing case is itself a result
        problems.append(f"{type(error).__name__}: {str(error)[:300]}")
    finally:
        if pull is not None and pull.poll() is None:
            pull.terminate()
            try:
                pull.wait(timeout=60)
            except subprocess.TimeoutExpired:
                pull.kill()
        if stderr_path.exists():
            tail = stderr_path.read_text(errors="replace").strip()
            if tail:
                result["pull_stderr"] = tail[-600:]
        source.stop()
        replica.stop()
    result["problems"] = problems
    # 'replicated' is what nightly_stages.py reads: the whole case passed
    result["replicated"] = not problems
    if problems:
        # nightly_stages.py reports this field as the reason
        result["replica_io_thread"] = [problem[:200] for problem in problems]
    return result


def main():
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    parser.add_argument("--mysql-basedir", type=Path, required=True)
    parser.add_argument("--binsrv", type=Path, required=True)
    parser.add_argument("--workdir", type=Path, required=True)
    parser.add_argument("--port", type=int, default=23470)
    parser.add_argument("--modes", default="position,gtid")
    parser.add_argument("--cases", default="basic",
                        help="'basic' (a single-threaded replica), 'mts' "
                        "(multi-threaded replicas) or both, comma-separated")
    parser.add_argument("--mts-configs", default=MTS_CONFIGS,
                        help="the mts cases as <workers>:<on|off> (replica_"
                        "preserve_commit_order), comma-separated")
    parser.add_argument("--seed", type=int, default=1,
                        help="the seed of the mts workload")
    args = parser.parse_args()
    args.mysql_basedir = args.mysql_basedir.expanduser()
    args.binsrv = args.binsrv.expanduser()
    args.workdir.mkdir(parents=True, exist_ok=True)
    cases = args.cases.split(",")
    results = []
    for mode in args.modes.split(","):
        if "basic" in cases:
            results.append(run_case(args, mode == "gtid"))
            print(json.dumps(results[-1]), flush=True)
        if "mts" in cases:
            for config in args.mts_configs.split(","):
                workers, order = config.split(":")
                results.append(run_mts_case(args, mode == "gtid",
                                            int(workers), order == "on"))
                print(json.dumps(results[-1]), flush=True)
    (args.workdir / "results.json").write_text(json.dumps(results, indent=2))
    return 0 if all(result["replicated"] for result in results) else 1


if __name__ == "__main__":
    sys.exit(main())
