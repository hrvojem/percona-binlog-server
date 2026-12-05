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

"""Restore a backup, then replay the binlogs PBS stored: point-in-time
recovery end to end.

A source runs a mixed write load (inserts, updates, deletes, multi-statement
transactions, binlog rotations) while 'pull' stores its binlogs. In the
middle of it two backups are taken, each recording where in the binlogs it
stands:

  mysqldump   --single-transaction --source-data=2 (and the GTID set in GTID
              mode): a logical backup
  clone       CLONE LOCAL DATA DIRECTORY (the clone plugin): a physical copy;
              performance_schema.clone_status records its binlog position
              and GTID set

Later the load is paused for a moment and that point is recorded (the row
checksums, @@gtid_executed and the binlog position); at the end the final
state is recorded. Each backup is restored into a server of its own, and
for each case a copy of it gets the binlogs PBS stored replayed with
'mysqlbinlog | mysql', from the backup's position on:

  <method>/<source>/<target>
    method   mysqldump | clone
    source   storage   the binlog files in PBS's storage directory
             listener  mysqlbinlog --read-from-remote-server from pull
    target   point     to the recorded point: --stop-position in position
                       mode, --include-gtids in GTID mode
             end       everything

The restored server must end with the source's rows at that point (row
checksums of every table) and, in GTID mode, the source's GTID set.
In position mode the stored binlogs carry the source's names and offsets,
so the backup's position applies to them as it is; in GTID mode
(rewrite) they do not, and the replay relies on GTIDs: every stored binlog
is replayed and the server skips what the backup already holds.
"""

import argparse
import json
import random
import re
import shutil
import subprocess
import sys
import threading
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

import fetch_crash_test as harness  # noqa: E402
import pull_replica_test as replication  # noqa: E402

TABLES = {
    "t": "id INT UNSIGNED NOT NULL AUTO_INCREMENT PRIMARY KEY, "
         "payload VARBINARY(2000), note VARCHAR(40)",
    "u": "k INT NOT NULL PRIMARY KEY, v BIGINT NOT NULL, "
         "touched TIMESTAMP(6) NOT NULL DEFAULT CURRENT_TIMESTAMP(6)",
}
CHECKSUMS = {
    "t": "COUNT(*), COALESCE(SUM(CRC32(CONCAT_WS('#', id, HEX(payload), "
         "COALESCE(note, '-')))), 0)",
    "u": "COUNT(*), COALESCE(SUM(CRC32(CONCAT_WS('#', k, v))), 0)",
}
REPLAY_SECONDS = 600
CATCH_UP_SECONDS = 120


def rows_state(server) -> dict:
    return {table: server.sql(f"SELECT {expr} FROM qa.{table}").strip()
            for table, expr in CHECKSUMS.items()}


def executed(server) -> str:
    return server.sql("SELECT @@GLOBAL.gtid_executed").strip().replace(
        "\\n", "").replace("\n", "")


def binlog_status(server) -> "tuple[str, int]":
    statement = ("SHOW BINARY LOG STATUS" if server.version() >= (8, 2, 0)
                 else "SHOW MASTER STATUS")
    fields = server.sql(statement).strip().split("\t")
    return fields[0], int(fields[1])


class Writer(threading.Thread):
    """The mixed write load; pause() waits for the statement in flight."""

    def __init__(self, server, seed: int):
        super().__init__(daemon=True)
        self.server = server
        self.random = random.Random(seed)
        self.lock = threading.Lock()
        self.stopped = threading.Event()
        self.statements = 0
        self.errors = []
        self.next_key = 1000

    def one(self) -> str:
        r = self.random.random()
        if r < 0.35:
            rows = ", ".join(
                f"(REPEAT('{self.random.choice('abcxyz')}', "
                f"{self.random.randint(1, 1500)}), "
                f"'n{self.random.randint(0, 99)}')"
                for _ in range(self.random.randint(1, 4)))
            return f"INSERT INTO qa.t (payload, note) VALUES {rows}"
        if r < 0.55:
            self.next_key += 1
            return (f"INSERT INTO qa.u (k, v) VALUES ({self.next_key}, "
                    f"{self.random.randint(0, 10**9)})")
        if r < 0.75:
            return (f"UPDATE qa.u SET v = v + {self.random.randint(1, 99)} "
                    f"WHERE k % 7 = {self.random.randint(0, 6)}")
        if r < 0.85:
            return (f"DELETE FROM qa.t WHERE id % 13 = "
                    f"{self.random.randint(0, 12)} LIMIT 2")
        if r < 0.97:
            self.next_key += 2
            return ("BEGIN; "
                    f"INSERT INTO qa.u (k, v) VALUES ({self.next_key - 1}, 1),"
                    f" ({self.next_key}, 2); "
                    "UPDATE qa.t SET note = 'txn' ORDER BY id DESC LIMIT 1; "
                    "COMMIT")
        return "FLUSH BINARY LOGS"

    def run(self):
        while not self.stopped.is_set():
            with self.lock:
                try:
                    self.server.sql(self.one())
                    self.statements += 1
                except RuntimeError as error:
                    self.errors.append(str(error).splitlines()[0][:200])

    def pause(self):
        self.lock.acquire()

    def resume(self):
        self.lock.release()

    def stop(self):
        self.stopped.set()
        self.join(timeout=60)


def tool(basedir: Path, name: str) -> str:
    return str(basedir / "bin" / name)


def stored_binlogs(binsrv) -> list:
    index = Path(binsrv.storage) / "binlog.index"
    return [Path(line).name for line in index.read_text().splitlines()
            if line.strip()]


def wait_for_pbs(source, binsrv, gtid_mode: bool, port: int) -> bool:
    """Waits until the storage holds everything the source wrote."""
    deadline = time.monotonic() + CATCH_UP_SECONDS
    while time.monotonic() < deadline:
        try:
            if gtid_mode:
                stored = []
                for name in stored_binlogs(binsrv):
                    meta = json.loads((Path(binsrv.storage) /
                                       f"{name}.json").read_text())
                    for key in ("previous_gtids", "added_gtids"):
                        if meta.get(key):
                            stored.append(meta[key])
                if source.sql(
                        f"SELECT GTID_SUBSET(@@GLOBAL.gtid_executed, "
                        f"'{','.join(stored)}')").strip() == "1":
                    return True
            else:
                name, position = binlog_status(source)
                names = stored_binlogs(binsrv)
                if names and names[-1] == name:
                    meta = json.loads((Path(binsrv.storage) /
                                       f"{name}.json").read_text())
                    if meta["size"] >= position:
                        return True
        except (OSError, ValueError, KeyError, RuntimeError):
            pass
        time.sleep(1)
    return False


def take_mysqldump(source, basedir: Path, path: Path, gtid_mode: bool) \
        -> dict:
    command = [tool(basedir, "mysqldump"), "--no-defaults",
               f"--socket={source.socket}", "-uroot",
               "--single-transaction", "--source-data=2", "--routines",
               "--triggers", "--databases", "qa",
               f"--set-gtid-purged={'ON' if gtid_mode else 'OFF'}",
               f"--result-file={path}"]
    run = subprocess.run(command, capture_output=True, text=True)
    if run.returncode != 0:
        raise RuntimeError("mysqldump: " + run.stderr.strip()[-300:])
    text = path.read_text(errors="replace")
    m = re.search(r"(?:SOURCE|MASTER)_LOG_FILE='([^']+)',\s*"
                  r"(?:SOURCE|MASTER)_LOG_POS=(\d+)", text)
    purged = re.search(r"GTID_PURGED\s*=\s*'\+?([^']*)'", text, re.S)
    return {"file": m[1], "position": int(m[2]),
            "gtids": (purged[1].replace("\n", "") if purged else "")}


def take_clone(source, path: Path) -> dict:
    """The binlog coordinates of a local clone are recorded in the clone's
    own performance_schema.clone_status (the donor's row has them empty):
    clone_coordinates() reads them once the clone runs."""
    source.sql("INSTALL PLUGIN clone SONAME 'mysql_clone.so'")
    source.sql(f"CLONE LOCAL DATA DIRECTORY = '{path}'")
    return {"file": None, "position": None, "gtids": None}


def clone_coordinates(restored) -> dict:
    row = restored.sql("SELECT BINLOG_FILE, BINLOG_POSITION, GTID_EXECUTED "
                       "FROM performance_schema.clone_status").strip()
    file_name, position, gtids = (row.split("\t") + ["", "", ""])[:3]
    if not file_name:
        raise RuntimeError(f"clone_status has no binlog position: {row!r}")
    return {"file": file_name, "position": int(position),
            "gtids": gtids.replace("\\n", "").replace("\n", "")}


def replay(server, basedir: Path, arguments: list) -> dict:
    """mysqlbinlog <arguments> | mysql into 'server'."""
    first = [tool(basedir, "mysqlbinlog"), "--no-defaults"] + arguments
    second = [tool(basedir, "mysql"), "--no-defaults",
              f"--socket={server.socket}", "-uroot",
              "--max-allowed-packet=64M"]
    producer = subprocess.Popen(first, stdout=subprocess.PIPE,
                                stderr=subprocess.PIPE)
    client = subprocess.Popen(second, stdin=producer.stdout,
                              stdout=subprocess.DEVNULL,
                              stderr=subprocess.PIPE)
    producer.stdout.close()
    try:
        client_errors = client.communicate(timeout=REPLAY_SECONDS)[1]
        producer_errors = producer.communicate(timeout=60)[1]
    except subprocess.TimeoutExpired:
        producer.kill()
        client.kill()
        return {"errors": [f"no end in {REPLAY_SECONDS} s"]}
    errors = []
    if client.returncode != 0:
        errors.append("mysql: " + client_errors.decode(
            errors="replace").strip()[-300:])
    if producer.returncode != 0:
        errors.append(f"mysqlbinlog (exit {producer.returncode}): " + " ".join(
            line for line in producer_errors.decode(
                errors="replace").splitlines()
            if "password on the command line" not in line)[-300:])
    return {"errors": errors}


def replay_arguments(case: dict, backup: dict, binsrv, gtid_mode: bool,
                     point: dict, pull_port: int) -> list:
    names = stored_binlogs(binsrv)
    arguments = []
    if gtid_mode:
        chosen = names
        if case["target"] == "point":
            arguments.append(f"--include-gtids={point['gtids']}")
    else:
        start = names.index(backup["file"])
        if case["target"] == "point":
            end = names.index(point["file"])
            chosen = names[start:end + 1]
            arguments.append(f"--stop-position={point['position']}")
        else:
            chosen = names[start:]
        arguments.append(f"--start-position={backup['position']}")
    if case["source"] == "storage":
        arguments += [str(Path(binsrv.storage) / name) for name in chosen]
    else:
        arguments += ["--read-from-remote-server", "--host=127.0.0.1",
                      f"--port={pull_port}",
                      f"--user={replication.PULL_USER}",
                      f"--password={replication.PULL_PASSWORD}",
                      "--get-server-public-key", "--ssl-mode=DISABLED"]
        arguments += chosen
    return arguments


def main():
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    parser.add_argument("--mysql-basedir", type=Path, required=True)
    parser.add_argument("--binsrv", type=Path, required=True)
    parser.add_argument("--workdir", type=Path, required=True)
    parser.add_argument("--port", type=int, default=24900)
    parser.add_argument("--mode", choices=["position", "gtid"],
                        default="position")
    parser.add_argument("--methods", default="mysqldump,clone")
    parser.add_argument("--seconds", type=int, default=8,
                        help="length of each phase of the write load")
    parser.add_argument("--seed", type=int, default=1)
    args = parser.parse_args()

    gtid_mode = args.mode == "gtid"
    work = args.workdir
    shutil.rmtree(work, ignore_errors=True)
    work.mkdir(parents=True)
    source = harness.MySQLServer(args.mysql_basedir, work / "source",
                                 args.port, gtid_mode, server_id=1)
    harness.SERVER = source
    harness.BINSRV = binsrv = harness.BinlogServer(
        args.binsrv, work / "binsrv", args.port, gtid_mode)
    binsrv.checkpoint_size = "1"
    pull_port = args.port + 2
    restore_port = args.port + 5
    results = []
    pull = None
    writer = None
    source.start()
    try:
        source.reset()
        for table, columns in TABLES.items():
            # reset() makes its own qa.t: this test's tables replace it
            source.sql(f"DROP TABLE IF EXISTS qa.{table}; "
                       f"CREATE TABLE qa.{table} ({columns}) ENGINE=InnoDB")
        for k in range(200):
            source.sql(f"INSERT INTO qa.u (k, v) VALUES ({k}, {k * 3})")
        binsrv.reset()
        binsrv.checkpoint_size = "1"
        pull = replication.start_pull(binsrv, pull_port,
                                      work / "pull.stderr")
        if pull.poll() is not None:
            raise RuntimeError("pull exited: " + binsrv.log_tail(8))
        writer = Writer(source, args.seed)
        writer.start()
        time.sleep(args.seconds)

        backups = {}
        for method in args.methods.split(","):
            target = work / f"backup-{method}"
            if method == "mysqldump":
                backups[method] = take_mysqldump(
                    source, args.mysql_basedir, work / "dump.sql", gtid_mode)
            else:
                backups[method] = take_clone(source, target)
        time.sleep(args.seconds)

        writer.pause()
        point_file, point_position = binlog_status(source)
        point = {"rows": rows_state(source), "gtids": executed(source),
                 "file": point_file, "position": point_position}
        writer.resume()
        time.sleep(args.seconds)
        writer.stop()
        end_file, end_position = binlog_status(source)
        end = {"rows": rows_state(source), "gtids": executed(source),
               "file": end_file, "position": end_position}
        caught_up = wait_for_pbs(source, binsrv, gtid_mode, pull_port)
        if not caught_up:
            raise RuntimeError("pull did not store everything in "
                               f"{CATCH_UP_SECONDS} s: " +
                               binsrv.log_tail(8)[-800:])
        setup = {"statements": writer.statements,
                 "writer_errors": writer.errors[:3],
                 "backups": backups, "point": point, "end": end,
                 "pbs_caught_up": caught_up,
                 "stored_binlogs": len(stored_binlogs(binsrv))}
        print(json.dumps({"setup": setup}), flush=True)

        for method, backup in backups.items():
            # the restored backup, as a stopped server to copy for each case
            base = work / f"restored-{method}"
            restored = harness.MySQLServer(
                args.mysql_basedir, base, restore_port, gtid_mode,
                server_id=3)
            if method == "clone":
                shutil.copytree(work / f"backup-{method}", restored.datadir)
                restored.start()
                backup.update(clone_coordinates(restored))
                print(json.dumps({"clone": backup}), flush=True)
            else:
                restored.start()
                restored.sql("RESET BINARY LOGS AND GTIDS"
                             if restored.version() >= (8, 2, 0)
                             else "RESET MASTER")
                with (work / "dump.sql").open() as dump:
                    load = subprocess.run(
                        [tool(args.mysql_basedir, "mysql"), "--no-defaults",
                         f"--socket={restored.socket}", "-uroot"],
                        stdin=dump, capture_output=True, text=True)
                if load.returncode != 0:
                    raise RuntimeError("loading the dump: " +
                                       load.stderr.strip()[-300:])
            restored.stop()
            for source_kind in ("storage", "listener"):
                for target_kind in ("point", "end"):
                    case = {"method": method, "source": source_kind,
                            "target": target_kind}
                    name = f"{method}/{source_kind}/{target_kind}"
                    result = {"case": name}
                    case_dir = work / "case"
                    shutil.rmtree(case_dir, ignore_errors=True)
                    shutil.copytree(base, case_dir,
                                    ignore=shutil.ignore_patterns(
                                        "mysqld.sock*", "*.pid"))
                    server = harness.MySQLServer(
                        args.mysql_basedir, case_dir, restore_port,
                        gtid_mode, server_id=3)
                    try:
                        server.start()
                        expected = point if target_kind == "point" else end
                        arguments = replay_arguments(
                            case, backup, binsrv, gtid_mode, expected,
                            pull_port)
                        result["replay"] = replay(server, args.mysql_basedir,
                                                  arguments)
                        got = rows_state(server)
                        result["rows_match"] = got == expected["rows"]
                        if not result["rows_match"]:
                            result["rows"] = {"want": expected["rows"],
                                              "got": got}
                        if gtid_mode:
                            # only the source's GTIDs: the restored server's
                            # own start-up (the harness's replication user)
                            # writes some under its own UUID
                            have = server.sql(
                                "SELECT GTID_SUBTRACT(@@GLOBAL.gtid_executed,"
                                " CONCAT(@@server_uuid, ':1-1000000000'))"
                            ).strip().replace("\\n", "").replace("\n", "")
                            result["gtids_match"] = source.sql(
                                f"SELECT GTID_SUBSET('{expected['gtids']}', "
                                f"'{have}') AND GTID_SUBSET('{have}', "
                                f"'{expected['gtids']}')").strip() == "1" \
                                if have else expected["gtids"] == ""
                            if not result["gtids_match"]:
                                result["gtids"] = {"want": expected["gtids"],
                                                   "got": have}
                        result["ok"] = (not result["replay"]["errors"] and
                                        result["rows_match"] and
                                        result.get("gtids_match", True))
                    except (RuntimeError, ValueError, OSError,
                            subprocess.SubprocessError) as error:
                        result.update(ok=False, error=str(error)[:400])
                    finally:
                        server.stop()
                        shutil.rmtree(case_dir, ignore_errors=True)
                    results.append(result)
                    print(json.dumps(result), flush=True)
            shutil.rmtree(base, ignore_errors=True)
    except (harness.Failure, RuntimeError, OSError, ValueError,
            subprocess.SubprocessError) as failure:
        results.append({"case": "setup", "ok": False,
                        "error": str(failure)[:500]})
        print(json.dumps(results[-1]), flush=True)
    finally:
        if writer is not None and writer.is_alive():
            writer.stop()
        if pull is not None and pull.poll() is None:
            pull.terminate()
        source.stop()
    failed = [result["case"] for result in results if not result["ok"]]
    print(json.dumps({"cases": len(results), "failures": len(failed),
                      "failed": failed, "mode": args.mode}))
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())
