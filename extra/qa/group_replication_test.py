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

"""'binlog_server pull' with a Group Replication group as its source.

Three mysqld on localhost form a single-primary group (the
group_replication plugin of the MySQL / Percona Server build; XCom on ports
of its own). 'pull' connects to the primary through a small TCP relay that
plays the part of MySQL Router: it forwards to whichever member is the
primary, and on a failover drops its connections and forwards to the new
one, so 'pull' sees a lost connection and reconnects to the same address.
A standalone MySQL replica replicates from 'pull'. While a writer inserts
rows (unique ids, a payload of varying size) on the current primary, the
cases run in order, each reporting one JSON line:

  bootstrap    member 1 bootstraps the group, member 2 joins; traffic;
  member_join  member 3 joins while the writer runs (distributed recovery
               from a donor's binlogs);
  failover     (GTID mode) the primary is shut down while the writer runs;
               the group elects a new primary, the relay switches to it
               and 'pull' must reconnect and go on from the new primary's
               binlogs, which name and place the transactions differently;
  rejoin       (GTID mode) the old primary restarts and rejoins as a
               secondary (recovery), traffic;
  repoint      (GTID mode) 'pull' is restarted with the current primary's
               own address in its configuration (what an operator without a
               router does), traffic;
  multi_primary the group switches to multi-primary mode; two writers
               insert on two members at once, plus conflicting updates of
               the same rows (some fail certification);
  storage      'pull' is stopped; 'binlog_server list' must answer with
               binlogs whose added GTIDs together are the group's
               GTID_EXECUTED, 'search_by_gtid_set' (GTID mode) must name
               a binlog holding each of a few GTIDs (first, last, view
               changes) and the whole set; a reset replica then replicates
               everything again from a new 'pull' over the storage.

After each case the replica must catch up: the same rows (count and
checksum) as the group, no applier error, and in GTID mode the group's
GTID_EXECUTED. Every insert the writer saw acknowledged must be there. The
stored binlogs must hold every GTID of the group once (none lost, none
twice) and the group's VIEW_CHANGE events. 'pull' must still run.

In position mode (--mode position) 'pull' cannot follow a failover (each
member has its own binlog names and positions), so failover, rejoin and
repoint are reported as skipped.

Example:

  PYTHONPATH=~/ws/qa/pylib python3 group_replication_test.py \\
    --mysql-basedir ~/ws/dist/mysql-8.4.8-linux-glibc2.28-x86_64-minimal \\
    --binsrv ~/ws/build-merge-debug/binlog_server \\
    --workdir ~/ws/qa/gr --port 34530 --mode gtid

Ports used: --port .. --port + 2 (members), + 3 .. + 5 (XCom), + 6 (the
relay), + 10 ('pull'), + 15 (the replica).
"""

import argparse
import json
import os
import select
import shutil
import socket
import struct
import subprocess
import sys
import threading
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

import fetch_crash_test as harness  # noqa: E402
import pull_replica_test as replication  # noqa: E402

GROUP_NAME = "a1b2c3d4-0000-4000-8000-00000000a5a5"
VIEW_CHANGE_EVENT = 37
GTID_LOG_EVENT = 33
CATCH_UP_SECONDS = 180
ONLINE_SECONDS = 120
DATABASE = "gr"


# ---------------------------------------------------------------------------
# the group
# ---------------------------------------------------------------------------

class Member(harness.MySQLServer):
    """A mysqld with the group_replication plugin, not yet in a group."""

    def __init__(self, basedir: Path, workdir: Path, port: int,
                 xcom_port: int, seeds: str, server_id: int):
        super().__init__(basedir, workdir, port, True, server_id)
        self.xcom_port = xcom_port
        self.seeds = seeds
        self.name = workdir.name

    def start(self):
        if not self.datadir.exists():
            subprocess.run(self._mysqld_args() + ["--initialize-insecure"],
                           check=True)
            fresh = True
        else:
            fresh = False
        self.process = subprocess.Popen(self._mysqld_args() + [
            f"--port={self.port}", f"--socket={self.socket}",
            "--mysqlx=OFF", f"--server-id={self.server_id}",
            f"--log-bin={harness.BINLOG_BASE_NAME}", "--binlog-format=ROW",
            "--gtid-mode=ON", "--enforce-gtid-consistency=ON",
            f"--max-binlog-size={harness.MAX_BINLOG_SIZE}",
            "--max-allowed-packet=64M", "--innodb-buffer-pool-size=128M",
            "--skip-replica-start", "--report-host=127.0.0.1",
            f"--report-port={self.port}",
            "--plugin-load-add=group_replication.so",
            f"--group-replication-group-name={GROUP_NAME}",
            f"--group-replication-local-address=127.0.0.1:{self.xcom_port}",
            f"--group-replication-group-seeds={self.seeds}",
            "--group-replication-start-on-boot=OFF",
            "--group-replication-bootstrap-group=OFF",
            "--group-replication-ip-allowlist=127.0.0.1/8",
            "--group-replication-recovery-get-public-key=ON",
            "--group-replication-autorejoin-tries=0",
        ], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        deadline = time.monotonic() + 120
        while time.monotonic() < deadline:
            if self.process.poll() is not None:
                raise RuntimeError(f"mysqld exited, see {self.error_log}")
            ping = subprocess.run(
                [str(self.basedir / "bin" / "mysqladmin"), "--no-defaults",
                 f"--socket={self.socket}", "-uroot", "ping"],
                capture_output=True)
            if ping.returncode == 0:
                break
            time.sleep(0.5)
        else:
            raise RuntimeError("mysqld did not start")
        if fresh:
            # local only: the members must not have GTIDs of their own
            self.sql(
                "SET SESSION SQL_LOG_BIN = 0; "
                f"CREATE USER IF NOT EXISTS '{harness.REPLICATION_USER}'@'%' "
                f"IDENTIFIED BY '{harness.REPLICATION_PASSWORD}'; "
                f"GRANT ALL ON *.* TO '{harness.REPLICATION_USER}'@'%'; "
                "SET SESSION SQL_LOG_BIN = 1; RESET BINARY LOGS AND GTIDS;"
                if self.version() >= (8, 2, 0) else
                "SET SESSION SQL_LOG_BIN = 0; "
                f"CREATE USER IF NOT EXISTS '{harness.REPLICATION_USER}'@'%' "
                f"IDENTIFIED BY '{harness.REPLICATION_PASSWORD}'; "
                f"GRANT ALL ON *.* TO '{harness.REPLICATION_USER}'@'%'; "
                "SET SESSION SQL_LOG_BIN = 1; RESET MASTER;")
            self.sql(
                "CHANGE REPLICATION SOURCE TO "
                f"SOURCE_USER = '{harness.REPLICATION_USER}', "
                f"SOURCE_PASSWORD = '{harness.REPLICATION_PASSWORD}' "
                "FOR CHANNEL 'group_replication_recovery';")

    def join(self, bootstrap: bool = False):
        if bootstrap:
            self.sql("SET GLOBAL group_replication_bootstrap_group = ON; "
                     "START GROUP_REPLICATION; "
                     "SET GLOBAL group_replication_bootstrap_group = OFF;")
        else:
            self.sql("START GROUP_REPLICATION;")
        deadline = time.monotonic() + ONLINE_SECONDS
        while time.monotonic() < deadline:
            if self.state() == "ONLINE":
                return
            time.sleep(1)
        raise RuntimeError(f"{self.name} is {self.state()}, not ONLINE, "
                           f"{ONLINE_SECONDS} s after joining")

    def state(self) -> str:
        try:
            return self.sql(
                "SELECT MEMBER_STATE FROM performance_schema."
                "replication_group_members WHERE MEMBER_ID = "
                "@@server_uuid").strip()
        except RuntimeError as error:
            return f"error: {str(error).splitlines()[0][:100]}"

    def running(self) -> bool:
        return self.process is not None and self.process.poll() is None


def primary_of(members: list) -> "Member | None":
    """The member the running members agree is the primary (single-primary
    mode), or None."""
    for member in members:
        if not member.running():
            continue
        try:
            port = member.sql(
                "SELECT MEMBER_PORT FROM performance_schema."
                "replication_group_members WHERE MEMBER_ROLE = 'PRIMARY' "
                "AND MEMBER_STATE = 'ONLINE'").strip()
        except RuntimeError:
            continue
        for candidate in members:
            if str(candidate.port) == port.split("\n")[0] and \
                    candidate.running():
                return candidate
    return None


def wait_for_primary(members: list, not_this: "Member | None",
                     seconds: int = 60) -> Member:
    deadline = time.monotonic() + seconds
    while time.monotonic() < deadline:
        primary = primary_of(members)
        if primary is not None and primary is not not_this:
            try:
                if primary.sql("SELECT @@GLOBAL.super_read_only"
                               ).strip() == "0":
                    return primary
            except RuntimeError:
                pass
        time.sleep(0.5)
    raise RuntimeError("the group elected no new writable primary")


# ---------------------------------------------------------------------------
# the router
# ---------------------------------------------------------------------------

class Relay:
    """Forwards every TCP connection on 'port' to 127.0.0.1:<target>;
    switch() changes the target and drops the open connections."""

    def __init__(self, port: int, target: int):
        self.target = target
        self.server = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        self.server.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        self.server.bind(("127.0.0.1", port))
        self.server.listen(16)
        self.lock = threading.Lock()
        self.pairs = []
        self.connections = 0
        self.stopped = False
        threading.Thread(target=self.accept, daemon=True).start()

    def accept(self):
        while not self.stopped:
            try:
                client, _ = self.server.accept()
            except OSError:
                return
            try:
                upstream = socket.create_connection(
                    ("127.0.0.1", self.target), timeout=5)
                upstream.settimeout(None)
            except OSError:
                client.close()
                continue
            with self.lock:
                self.pairs.append((client, upstream))
                self.connections += 1
            threading.Thread(target=self.pump, args=(client, upstream),
                             daemon=True).start()

    @staticmethod
    def pump(client, upstream):
        sockets = [client, upstream]
        try:
            while True:
                readable, _, _ = select.select(sockets, [], [], 1)
                for side in readable:
                    data = side.recv(65536)
                    if not data:
                        raise OSError("closed")
                    (upstream if side is client else client).sendall(data)
        except OSError:
            pass
        finally:
            for side in sockets:
                try:
                    side.close()
                except OSError:
                    pass

    def switch(self, target: int):
        with self.lock:
            self.target = target
            pairs, self.pairs = self.pairs, []
        for pair in pairs:
            for side in pair:
                try:
                    side.shutdown(socket.SHUT_RDWR)
                except OSError:
                    pass

    def stop(self):
        self.stopped = True
        self.switch(self.target)
        self.server.close()


# ---------------------------------------------------------------------------
# the workload
# ---------------------------------------------------------------------------

class Writer:
    """Inserts rows with unique ids on 'target()' (the current primary)
    until stopped: five autocommitted inserts per client call. Ids of
    calls that succeeded are 'acknowledged'; a failed call leaves its ids
    'unknown' (some may have committed)."""

    def __init__(self, target, first_id: int, tag: str):
        self.target = target
        self.next_id = first_id
        self.tag = tag
        self.acknowledged = set()
        self.unknown = set()
        self.errors = 0
        self.stop_event = threading.Event()
        self.thread = None

    def start(self):
        self.stop_event.clear()
        self.thread = threading.Thread(target=self.run, daemon=True)
        self.thread.start()
        return self

    def run(self):
        while not self.stop_event.is_set():
            ids = list(range(self.next_id, self.next_id + 5))
            self.next_id += 5
            statements = " ".join(
                f"INSERT INTO {DATABASE}.t (id, tag, payload) VALUES "
                f"({row}, '{self.tag}', REPEAT('p', {(row * 997) % 20000}));"
                for row in ids)
            member = self.target()
            try:
                if member is None:
                    raise RuntimeError("no primary")
                member.sql(statements)
                self.acknowledged.update(ids)
            except RuntimeError:
                self.unknown.update(ids)
                self.errors += 1
                time.sleep(0.2)

    def stop(self):
        self.stop_event.set()
        if self.thread is not None:
            self.thread.join(timeout=60)


def table_state(server) -> str:
    return server.sql(
        f"SELECT COUNT(*), COALESCE(SUM(CRC32(CONCAT(id, tag, "
        f"LENGTH(payload), COALESCE(note, '')))), 0) FROM {DATABASE}.t"
    ).strip()


def ids_of(server) -> set:
    return {int(line) for line in server.sql(
        f"SELECT id FROM {DATABASE}.t").split() if line}


def executed(server) -> str:
    return server.sql("SELECT @@GLOBAL.GTID_EXECUTED").strip().replace(
        "\\n", "").replace("\n", "")


def same_set(server, first: str, second: str) -> bool:
    return server.sql(
        f"SELECT GTID_SUBSET('{first}', '{second}') AND "
        f"GTID_SUBSET('{second}', '{first}')").strip() == "1"


def thread_errors(replica) -> list:
    errors = []
    for table in ("replication_connection_status",
                  "replication_applier_status_by_worker"):
        for line in replica.sql(
                "SELECT LAST_ERROR_NUMBER, LAST_ERROR_MESSAGE FROM "
                f"performance_schema.{table}").splitlines():
            number, _, message = line.partition("\t")
            if number not in ("", "0"):
                errors.append(f"{number}: {message[:300]}")
    return errors


# ---------------------------------------------------------------------------
# the storage
# ---------------------------------------------------------------------------

def stored_files(binsrv) -> list:
    return [binsrv.storage / name for name in binsrv.indexed_binlogs()
            if (binsrv.storage / name).exists()]


def stored_gtids(binsrv) -> dict:
    """GTID ('uuid:gno') -> how many times the stored binlogs hold it, up to
    each binlog's checkpointed size; and the number of VIEW_CHANGE
    events."""
    counts = {}
    views = 0
    for path in stored_files(binsrv):
        data = path.read_bytes()
        metadata = path.with_name(path.name + ".json")
        if metadata.exists():
            data = data[:json.loads(metadata.read_text())["size"]]
        for offset, type_code, _ in harness.parse_events(data):
            body = offset + harness.COMMON_HEADER_SIZE
            if type_code == GTID_LOG_EVENT:
                sid = data[body + 1:body + 17].hex()
                sid = (f"{sid[:8]}-{sid[8:12]}-{sid[12:16]}-{sid[16:20]}-"
                       f"{sid[20:]}")
                gno = struct.unpack_from("<q", data, body + 17)[0]
                key = f"{sid}:{gno}"
                counts[key] = counts.get(key, 0) + 1
            elif type_code == VIEW_CHANGE_EVENT:
                views += 1
    return {"gtids": counts, "view_changes": views}


def source_view_changes(member) -> int:
    total = 0
    for name in member.binlog_names():
        total += sum(1 for _, type_code, _ in harness.parse_events(
            member.binlog_path(name).read_bytes())
            if type_code == VIEW_CHANGE_EVENT)
    return total


def as_gtid_set(gtids) -> str:
    """'uuid:1-3:5,...' from 'uuid:gno' strings."""
    by_sid = {}
    for gtid in gtids:
        sid, gno = gtid.rsplit(":", 1)
        by_sid.setdefault(sid, []).append(int(gno))
    parts = []
    for sid, numbers in sorted(by_sid.items()):
        numbers.sort()
        ranges = []
        start = previous = numbers[0]
        for number in numbers[1:]:
            if number != previous + 1:
                ranges.append((start, previous))
                start = number
            previous = number
        ranges.append((start, previous))
        parts.append(sid + "".join(
            f":{first}" if first == last else f":{first}-{last}"
            for first, last in ranges))
    return ",".join(parts)


def binsrv_query(binsrv, *arguments: str) -> dict:
    completed = subprocess.run(
        [str(binsrv.binary), arguments[0], str(binsrv.config_path),
         *arguments[1:]], capture_output=True, timeout=120,
        env=dict(os.environ, AWS_EC2_METADATA_DISABLED="true"))
    try:
        answer = json.loads(completed.stdout.decode(errors="replace"))
    except ValueError:
        answer = {}
    return {"exit": completed.returncode, "status": answer.get("status"),
            "message": str(answer.get("message", ""))[:200] or
            completed.stderr.decode(errors="replace").strip()[-200:],
            "result": answer.get("result") or []}


# ---------------------------------------------------------------------------
# the test
# ---------------------------------------------------------------------------

class GroupTest:
    def __init__(self, args):
        self.args = args
        self.gtid_mode = args.mode == "gtid"
        port = args.port
        seeds = ",".join(f"127.0.0.1:{port + 3 + index}" for index in range(3))
        self.members = []
        for index in range(3):
            member = Member(args.mysql_basedir,
                            args.workdir / f"member{index + 1}",
                            port + index, port + 3 + index, seeds,
                            server_id=index + 1)
            shutil.rmtree(member.datadir, ignore_errors=True)
            self.members.append(member)
        self.relay_port = port + 6
        self.pull_port = port + 10
        self.replica = harness.MySQLServer(
            args.mysql_basedir, args.workdir / "replica", port + 15, True,
            server_id=100)
        shutil.rmtree(self.replica.datadir, ignore_errors=True)
        self.binsrv = harness.BinlogServer(
            args.binsrv, args.workdir / "binsrv", self.relay_port,
            self.gtid_mode)
        harness.BINSRV = self.binsrv
        self.binsrv.reset()
        self.binsrv.checkpoint_size = "1"
        self.relay = None
        self.pull = None
        self.primary = None
        self.writers = []
        self.next_id = 1
        self.pull_starts = 0

    # -- helpers ------------------------------------------------------------

    def writer(self, target=None, tag="w") -> Writer:
        writer = Writer(target or (lambda: self.primary), self.next_id, tag)
        self.next_id += 10_000_000
        self.writers.append(writer)
        return writer.start()

    def start_pull(self):
        self.pull = replication.start_pull(self.binsrv, self.pull_port)
        self.pull_starts += 1

    def start_replica(self, prepare: str = ""):
        start = ("SOURCE_AUTO_POSITION=1" if self.gtid_mode else
                 "SOURCE_LOG_FILE='binlog.000001', SOURCE_LOG_POS=4")
        replication.replicate_from_pull(self.replica, self.pull_port, True,
                                        start, prepare)

    def online(self) -> list:
        return [member for member in self.members if member.running()]

    def check(self, result: dict) -> dict:
        """Waits for the replica to catch up with the group and checks
        everything; returns 'result' with the findings and 'ok'."""
        reference = self.primary or self.online()[0]
        expected_state = table_state(reference)
        expected_set = executed(reference)
        # every running member agrees
        result["members_agree"] = all(
            same_set(reference, executed(member), expected_set)
            for member in self.online())
        deadline = time.monotonic() + CATCH_UP_SECONDS
        caught_up = False
        while time.monotonic() < deadline:
            try:
                state = table_state(self.replica)
                replica_set = executed(self.replica)
            except RuntimeError:
                state, replica_set = "", ""
            if state == expected_state and (
                    not self.gtid_mode or
                    same_set(reference, replica_set, expected_set)):
                caught_up = True
                break
            if thread_errors(self.replica):
                break
            time.sleep(1)
        result["caught_up"] = caught_up
        result["group_rows"] = expected_state
        if not caught_up:
            try:
                result["replica_rows"] = table_state(self.replica)
            except RuntimeError as error:
                result["replica_rows"] = str(error)[:200]
            result["replica_gtid_executed"] = executed(self.replica)[:300]
            result["group_gtid_executed"] = expected_set[:300]
        result["replica_errors"] = thread_errors(self.replica)
        acknowledged = set().union(*(w.acknowledged for w in self.writers))
        group_ids = ids_of(reference)
        try:
            replica_ids = ids_of(self.replica)
        except RuntimeError as error:
            # the replica never got the schema (its I/O thread refused the
            # source, e.g. ticket 30: a position-mode PBS reports
            # GTID_MODE = OFF); 'replica_errors' says why
            replica_ids = set()
            result["replica_rows"] = str(error).splitlines()[0][:200]
        result["acknowledged_inserts"] = len(acknowledged)
        result["lost_acknowledged"] = sorted(acknowledged - replica_ids)[:20]
        result["lost_in_group"] = sorted(acknowledged - group_ids)[:20]
        # the storage: every GTID of the group, once
        stored = stored_gtids(self.binsrv)
        twice = sorted(gtid for gtid, times in stored["gtids"].items()
                       if times > 1)
        result["stored_gtids"] = len(stored["gtids"])
        result["stored_twice"] = twice[:10]
        if self.gtid_mode or stored["gtids"]:
            stored_set = as_gtid_set(stored["gtids"])
            result["storage_equals_group"] = same_set(
                reference, stored_set, expected_set) if stored_set else False
            if not result["storage_equals_group"]:
                result["missing_from_storage"] = reference.sql(
                    f"SELECT GTID_SUBTRACT('{expected_set}', "
                    f"'{stored_set}')").strip()[:300]
                result["extra_in_storage"] = reference.sql(
                    f"SELECT GTID_SUBTRACT('{stored_set}', "
                    f"'{expected_set}')").strip()[:300]
        result["view_changes_stored"] = stored["view_changes"]
        result["view_changes_on_primary"] = source_view_changes(reference)
        result["pull_alive"] = self.pull is not None and \
            self.pull.poll() is None
        if self.relay is not None:
            result["relay_connections"] = self.relay.connections
        result["ok"] = bool(
            result["members_agree"] and caught_up and
            not result["replica_errors"] and
            not result["lost_acknowledged"] and not result["lost_in_group"]
            and not twice and result.get("storage_equals_group", True) and
            # MySQL 8.3 and later write no VIEW_CHANGE events: only what
            # the primary has must be stored
            (result["view_changes_stored"] > 0 or
             result["view_changes_on_primary"] == 0) and
            result["pull_alive"] and
            result.get("ok", True))
        if not result["ok"]:
            result["pull_log"] = self.binsrv.log_tail(8)[-1200:]
        return result

    def run_traffic(self, seconds: float):
        writer = self.writer()
        time.sleep(seconds)
        writer.stop()

    # -- cases --------------------------------------------------------------

    def bootstrap(self) -> dict:
        first, second, _ = self.members
        first.start()
        first.join(bootstrap=True)
        self.primary = first
        first.sql(f"CREATE DATABASE {DATABASE}; CREATE TABLE {DATABASE}.t "
                  "(id BIGINT PRIMARY KEY, tag VARCHAR(20), "
                  "payload MEDIUMBLOB, note VARCHAR(40)) ENGINE=InnoDB;")
        second.start()
        second.join()
        self.relay = Relay(self.relay_port, first.port)
        self.replica.start()
        self.start_pull()
        self.start_replica()
        self.run_traffic(8)
        return self.check({"members": [m.name for m in self.online()],
                           "primary": self.primary.name})

    def member_join(self) -> dict:
        writer = self.writer()
        time.sleep(2)
        third = self.members[2]
        third.start()
        third.join()
        time.sleep(3)
        writer.stop()
        return self.check({"members": [m.name for m in self.online()],
                           "joined": third.name})

    def failover(self) -> dict:
        old = self.primary
        writer = self.writer()
        time.sleep(3)
        started = time.monotonic()
        # the writer finds no primary until the new one is known
        self.primary = None
        old.stop()
        new = wait_for_primary(self.online(), old)
        result = {"old_primary": old.name, "new_primary": new.name,
                  "election_seconds": round(time.monotonic() - started, 1)}
        self.primary = new
        self.relay.switch(new.port)
        time.sleep(8)
        writer.stop()
        result["writer_errors"] = writer.errors
        return self.check(result)

    def rejoin(self) -> dict:
        old = next(member for member in self.members if not member.running())
        writer = self.writer()
        old.start()
        old.join()
        time.sleep(3)
        writer.stop()
        return self.check({"rejoined": old.name,
                           "members": [m.name for m in self.online()]})

    def repoint(self) -> dict:
        self.pull.terminate()
        self.pull.wait(timeout=120)
        self.binsrv.port = self.primary.port
        self.start_pull()
        self.run_traffic(5)
        return self.check({"pull_connects_to": self.primary.name})

    def multi_primary(self) -> dict:
        self.primary.sql(
            "SELECT group_replication_switch_to_multi_primary_mode();")
        writers = [member for member in self.online()][:2]
        first = self.writer(lambda: writers[0], "mp1")
        second = self.writer(lambda: writers[1], "mp2")
        conflicts = {"ok": 0, "failed": 0}

        def conflict(member):
            for round_ in range(30):
                try:
                    member.sql(f"UPDATE {DATABASE}.t SET note = "
                               f"'{member.name}-{round_}' WHERE id <= 50;")
                    conflicts["ok"] += 1
                except RuntimeError:
                    conflicts["failed"] += 1

        threads = [threading.Thread(target=conflict, args=(member,))
                   for member in writers]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join()
        time.sleep(3)
        first.stop()
        second.stop()
        result = {"writers_on": [member.name for member in writers],
                  "conflicting_updates": conflicts}
        mode = self.primary.sql(
            "SELECT @@GLOBAL.group_replication_single_primary_mode").strip()
        result["single_primary_mode"] = mode
        return self.check(result)

    def storage(self) -> dict:
        reference = self.primary or self.online()[0]
        expected_set = executed(reference)
        self.pull.terminate()
        self.pull.wait(timeout=120)
        result = {}
        listed = binsrv_query(self.binsrv, "list")
        result["list"] = {"exit": listed["exit"], "status": listed["status"],
                          "binlogs": len(listed["result"])}
        ok = listed["exit"] == 0 and listed["status"] == "success" and \
            bool(listed["result"])
        if self.gtid_mode:
            added = [str(entry.get("added_gtids") or "")
                     for entry in listed["result"] if isinstance(entry, dict)]
            union = ",".join(text for text in added if text)
            result["list"]["added_gtids_equal_group"] = bool(union) and \
                same_set(reference, union, expected_set)
            ok = ok and result["list"]["added_gtids_equal_group"]
            # probes: the first and last GTIDs, the view changes' GTIDs
            stored = stored_gtids(self.binsrv)["gtids"]
            ordered = sorted(stored, key=lambda gtid: (
                gtid.rsplit(":", 1)[0], int(gtid.rsplit(":", 1)[1])))
            probes = [expected_set] + ordered[:2] + ordered[-2:] + \
                ordered[len(ordered) // 2:len(ordered) // 2 + 1]
            holders = {str(entry.get("name")): str(entry.get("added_gtids")
                                                   or "")
                       for entry in listed["result"]
                       if isinstance(entry, dict)}
            wrong = []
            for probe in probes:
                answer = binsrv_query(self.binsrv, "search_by_gtid_set",
                                      probe)
                named = [str(entry.get("name")) for entry in answer["result"]
                         if isinstance(entry, dict)]
                covered = ",".join(holders.get(name, "") for name in named
                                   if holders.get(name))
                if answer["status"] != "success" or not covered or \
                        reference.sql(f"SELECT GTID_SUBSET('{probe}', "
                                      f"'{covered}')").strip() != "1":
                    wrong.append({"probe": probe[:80],
                                  "status": answer["status"],
                                  "message": answer["message"][:120],
                                  "named": named[-3:]})
            result["search_by_gtid_set"] = {"probes": len(probes),
                                            "wrong": wrong}
            ok = ok and not wrong
        # everything again, from the storage, into a reset replica
        self.start_pull()
        self.replica.sql("STOP REPLICA; RESET REPLICA ALL;")
        self.start_replica(f"SET SESSION SQL_LOG_BIN = 0; DROP DATABASE IF "
                           f"EXISTS {DATABASE}; SET SESSION SQL_LOG_BIN = 1;")
        result["replay"] = True
        return self.check(dict(result, ok=ok))

    def run(self) -> list:
        cases = [("bootstrap", self.bootstrap),
                 ("member_join", self.member_join),
                 ("failover", self.failover),
                 ("rejoin", self.rejoin),
                 ("repoint", self.repoint),
                 ("multi_primary", self.multi_primary),
                 ("storage", self.storage)]
        wanted = self.args.cases.split(",") if self.args.cases else None
        results = []
        broken = None
        try:
            for name, case in cases:
                if wanted and name not in wanted and name not in (
                        "bootstrap", "storage"):
                    continue
                if not self.gtid_mode and name in ("failover", "rejoin",
                                                   "repoint"):
                    result = {"case": name, "ok": True, "skipped":
                              "position mode cannot follow a new source: "
                              "each member has its own binlog names and "
                              "positions"}
                elif broken is not None:
                    result = {"case": name, "ok": False,
                              "skipped": f"after {broken} failed to run"}
                else:
                    started = time.monotonic()
                    try:
                        result = {"case": name, **case()}
                    except Exception as error:  # noqa: BLE001
                        for writer in self.writers:
                            writer.stop()
                        result = {"case": name, "ok": False,
                                  "exception": f"{type(error).__name__}: "
                                               f"{error}"[:500],
                                  "pull_log": self.binsrv.log_tail(8)[-800:]}
                        broken = name
                    result["seconds"] = round(time.monotonic() - started, 1)
                results.append(result)
                print(json.dumps(result), flush=True)
        finally:
            for writer in self.writers:
                writer.stop()
            if self.pull is not None and self.pull.poll() is None:
                self.pull.terminate()
                self.pull.wait(timeout=120)
            if self.relay is not None:
                self.relay.stop()
            for member in self.members:
                if member.running():
                    try:
                        member.sql("STOP GROUP_REPLICATION;")
                    except RuntimeError:
                        pass
                member.stop()
            self.replica.stop()
        return results


def main():
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    parser.add_argument("--mysql-basedir", type=Path, required=True)
    parser.add_argument("--binsrv", type=Path, required=True)
    parser.add_argument("--workdir", type=Path, required=True)
    parser.add_argument("--port", type=int, default=34530)
    parser.add_argument("--mode", choices=["position", "gtid"],
                        default="gtid")
    parser.add_argument("--cases", default="",
                        help="comma-separated cases (default: all; "
                             "bootstrap and storage always run)")
    args = parser.parse_args()
    args.mysql_basedir = args.mysql_basedir.expanduser()
    args.binsrv = args.binsrv.expanduser()
    args.workdir = args.workdir.expanduser().resolve()
    args.workdir.mkdir(parents=True, exist_ok=True)
    if not (args.mysql_basedir / "lib" / "plugin" /
            "group_replication.so").exists():
        print(json.dumps({"case": "bootstrap", "ok": True, "skipped":
                          "no group_replication plugin in this build"}))
        return 0
    results = GroupTest(args).run()
    (args.workdir / "results.json").write_text(json.dumps(results, indent=2))
    return 0 if all(result.get("ok") for result in results) else 1


if __name__ == "__main__":
    sys.exit(main())
