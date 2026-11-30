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

"""Randomized crash / resume test for 'binlog_server fetch' against a real
MySQL server, as a Hypothesis (https://hypothesis.works) stateful test.

Every test case starts from empty binary logs on a dedicated MySQL server and
an empty Binlog Server storage, then runs a generated sequence of steps:

- running a workload on the server: transactions with rows of various sizes
  (up to 17 MB, above the 16 MB packet limit), several statements per
  transaction, and DDL statements;
- 'FLUSH BINARY LOGS';
- running 'binlog_server fetch' until it has caught up (it must exit with 0);
- starting 'binlog_server fetch' while a workload runs and killing it with
  SIGKILL once the storage holds a generated number of bytes (or after a
  timeout);
- changing the storage checkpoint settings used by later runs.

After every step, each binlog file in the storage must be a prefix of the
server's binlog file with the same name, ending at a transaction boundary,
and listed in 'binlog.index' in order. After a 'fetch' that ran to the end,
the storage must hold exactly the server's binlog files, byte for byte.

With '--storage s3', the storage is a prefix in a bucket of an S3-compatible
server whose objects are files under '--s3-bucket-dir' (as with the POSIX
backend of Versity S3 Gateway), which is where the checks read them. With
'--s3-fault-control' (the control URL of s3_fault_proxy.py, placed between
binlog_server and the S3 server), a further step runs 'fetch' while the proxy
injects a fault into chosen S3 requests (an error response, a lost request,
a lost response, a stall or a cut-off response body): 'fetch' must exit
with 0 or 1 in time, the checks above must hold, and once the fault is
cleared, a complete 'fetch' must still produce exact copies.

With '--fsfault-lib' (the fsfault LD_PRELOAD library, file storage only), a
step runs 'fetch' while chosen file system calls in the storage directory
fail (open for writing, write, fsync, rename or truncate, with ENOSPC or
EIO), with the same checks.

In GTID mode the binlog server runs in 'rewrite' mode (mandatory since
upstream 4717df9) and writes its own binlog files, so the checks compare
transactions: the stored ones must be a prefix of the server's during the
run, and all of them after a complete fetch.

With '--tolerate-ticket-14' (GTID mode, file comparison), the checks accept the two known
effects of ticket 14 (PBS-80) and nothing else: a closed binlog stored without the
ROTATE event that ends it on the server, server binlogs that hold no
transactions missing from the storage and from 'binlog.index', and such a
binlog stored with only the binlog magic (indexed while it was the server's
current one, then rotated away while fetch was not running: the storage
writes a binlog's preamble with its first transaction, and the GTID-mode
resume starts in the next binlog). The test
prints how many times it accepted them. Mandatory 'rewrite' mode fixes
ticket 14 (PBS-80), so the option only matters for upgrade_test, whose old
binary still writes storage with ticket 14's effects.

Requirements: Python 3.10+, Hypothesis (found through PYTHONPATH or
installed), a MySQL 8.0 / 8.4 binary distribution and a 'binlog_server'
binary. Example:

  PYTHONPATH=~/ws/qa/pylib python3 fetch_crash_test.py \\
    --mysql-basedir ~/ws/dist/mysql-8.4.8-linux-glibc2.28-x86_64-minimal \\
    --binsrv ~/ws/percona-binlog-server-build-debug_gcc14/binlog_server \\
    --mode gtid --examples 20 --workdir ~/ws/qa/run-gtid
"""

import argparse
import json
import os
import shutil
import signal
import struct
import subprocess
import sys
import threading
import time
import urllib.parse
import urllib.request
import zlib
from pathlib import Path

from hypothesis import HealthCheck, Phase, settings
from hypothesis.database import DirectoryBasedExampleDatabase
from hypothesis import strategies as st
from hypothesis.stateful import (RuleBasedStateMachine, initialize,
                                 invariant, precondition, rule,
                                 run_state_machine_as_test)

from leftovers import stop_leftover_processes

REPLICATION_USER = "rpl"
# an empty password: full caching_sha2_password authentication needs a
# secure connection, which binlog_server does not use by default
REPLICATION_PASSWORD = ""
BINLOG_BASE_NAME = "binlog"
# small binary logs, so that the server rotates them on its own as well
MAX_BINLOG_SIZE = 65536
FETCH_TIMEOUT_SECONDS = 120
KILL_TIMEOUT_SECONDS = 5.0

# binlog event type codes
STOP_EVENT = 3
ROTATE_EVENT = 4
FORMAT_DESCRIPTION_EVENT = 15
GTID_LOG_EVENT = 33
ANONYMOUS_GTID_LOG_EVENT = 34
PREVIOUS_GTIDS_LOG_EVENT = 35
GTID_TAGGED_LOG_EVENT = 42
TRANSACTION_START_EVENTS = {GTID_LOG_EVENT, ANONYMOUS_GTID_LOG_EVENT,
                            GTID_TAGGED_LOG_EVENT}
BINLOG_MAGIC = b"\xfebin"
COMMON_HEADER_SIZE = 19
FLAGS_OFFSET = 17
LOG_EVENT_BINLOG_IN_USE_F = 0x1
CHECKSUM_SIZE = 4


class Failure(AssertionError):
    pass


# --tolerate-ticket-14: how often each known effect was accepted
TOLERATE_TICKET_14 = False
TICKET_14_HITS = {"missing_rotate": 0, "skipped_binlog": 0,
                  "magic_only_binlog": 0}


# ---------------------------------------------------------------------------
# MySQL server
# ---------------------------------------------------------------------------

class MySQLServer:
    def __init__(self, basedir: Path, workdir: Path, port: int,
                 gtid_mode: bool, server_id: int = 1):
        self.basedir = basedir
        self.server_id = server_id
        self.datadir = workdir / "data"
        self.socket = workdir / "mysqld.sock"
        self.error_log = workdir / "mysqld.err"
        self.port = port
        self.gtid_mode = gtid_mode
        self.process = None
        stop_leftover_processes(workdir)
        workdir.mkdir(parents=True, exist_ok=True)

    def _mysqld_args(self):
        return [
            str(self.basedir / "bin" / "mysqld"), "--no-defaults",
            f"--basedir={self.basedir}", f"--datadir={self.datadir}",
            f"--log-error={self.error_log}",
        ]

    def start(self):
        if not self.datadir.exists():
            subprocess.run(self._mysqld_args() + ["--initialize-insecure"],
                           check=True)
        gtid = "ON" if self.gtid_mode else "OFF"
        self.process = subprocess.Popen(self._mysqld_args() + [
            f"--port={self.port}", f"--socket={self.socket}",
            "--mysqlx=OFF", f"--server-id={self.server_id}",
            f"--log-bin={BINLOG_BASE_NAME}", "--binlog-format=ROW",
            f"--gtid-mode={gtid}", f"--enforce-gtid-consistency={gtid}",
            f"--max-binlog-size={MAX_BINLOG_SIZE}",
            "--max-allowed-packet=64M", "--innodb-buffer-pool-size=256M",
        ], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        deadline = time.monotonic() + 120
        while time.monotonic() < deadline:
            if self.process.poll() is not None:
                raise RuntimeError(
                    f"mysqld exited, see {self.error_log}")
            ping = subprocess.run(
                [str(self.basedir / "bin" / "mysqladmin"), "--no-defaults",
                 f"--socket={self.socket}", "-uroot", "ping"],
                capture_output=True)
            if ping.returncode == 0:
                break
            time.sleep(0.5)
        else:
            raise RuntimeError("mysqld did not start")
        self.sql(
            f"CREATE USER IF NOT EXISTS '{REPLICATION_USER}'@'%' "
            f"IDENTIFIED BY '{REPLICATION_PASSWORD}';"
            f"GRANT ALL ON *.* TO '{REPLICATION_USER}'@'%';")

    def stop(self):
        if self.process is None:
            return
        subprocess.run(
            [str(self.basedir / "bin" / "mysqladmin"), "--no-defaults",
             f"--socket={self.socket}", "-uroot", "shutdown"],
            capture_output=True)
        try:
            self.process.wait(timeout=120)
        except subprocess.TimeoutExpired:
            self.process.kill()
        self.process = None

    def sql(self, statements: str, max_packet: str = "64M") -> str:
        result = subprocess.run(
            [str(self.basedir / "bin" / "mysql"), "--no-defaults",
             f"--socket={self.socket}", "-uroot", "-N", "-B",
             f"--max-allowed-packet={max_packet}", "-e", statements],
            capture_output=True, text=True)
        if result.returncode != 0:
            raise RuntimeError(f"SQL failed: {result.stderr.strip()}\n"
                               f"{statements[:300]}")
        return result.stdout

    def version(self) -> tuple:
        text = self.sql("SELECT VERSION()").strip()
        return tuple(int(part) for part in text.split("-")[0].split("."))

    def reset(self):
        """Empty binary logs, GTID state and test tables."""
        self.sql("DROP DATABASE IF EXISTS qa; CREATE DATABASE qa;")
        if self.version() >= (8, 2, 0):
            self.sql("RESET BINARY LOGS AND GTIDS")
        else:
            self.sql("RESET MASTER")
        self.sql("CREATE TABLE qa.t (id INT UNSIGNED NOT NULL AUTO_INCREMENT "
                 "PRIMARY KEY, payload LONGBLOB) ENGINE=InnoDB")

    def binlog_names(self) -> list:
        rows = self.sql("SHOW BINARY LOGS").splitlines()
        return [row.split("\t")[0] for row in rows if row]

    def binlog_path(self, name: str) -> Path:
        return self.datadir / name

    def binlog_as_sent(self, name: str) -> bytes:
        """The binlog file as the server sends it to a replica: the server
        marks the FORMAT_DESCRIPTION event of the binlog it is writing with
        LOG_EVENT_BINLOG_IN_USE_F, and clears that flag (recomputing the
        event checksum) when sending it."""
        data = bytearray(self.binlog_path(name).read_bytes())
        events = parse_events(bytes(data))
        if events and events[0][1] == FORMAT_DESCRIPTION_EVENT:
            offset, _, size = events[0]
            flags = struct.unpack_from("<H", data, offset + FLAGS_OFFSET)[0]
            if flags & LOG_EVENT_BINLOG_IN_USE_F:
                struct.pack_into("<H", data, offset + FLAGS_OFFSET,
                                 flags & ~LOG_EVENT_BINLOG_IN_USE_F)
                # a FORMAT_DESCRIPTION event always ends with a checksum
                payload_end = offset + size - CHECKSUM_SIZE
                struct.pack_into("<I", data, payload_end,
                                 zlib.crc32(data[offset:payload_end]))
        return bytes(data)


# ---------------------------------------------------------------------------
# binlog files
# ---------------------------------------------------------------------------

def parse_events(data: bytes) -> list:
    """(offset, type code, size) of every complete event."""
    if data[:4] != BINLOG_MAGIC:
        raise Failure("binlog file does not start with the binlog magic")
    events = []
    offset = 4
    while offset + COMMON_HEADER_SIZE <= len(data):
        type_code = data[offset + 4]
        size = struct.unpack_from("<I", data, offset + 9)[0]
        if size < COMMON_HEADER_SIZE or offset + size > len(data):
            break
        events.append((offset, type_code, size))
        offset += size
    return events


def transaction_boundaries(data: bytes) -> set:
    """Lengths at which a prefix of a binlog file holds no partial
    transaction: the magic, after each preamble event, before each
    transaction, before and after the closing ROTATE / STOP, and the end of
    the file."""
    events = parse_events(data)
    result = {4}
    for offset, type_code, size in events:
        if type_code in TRANSACTION_START_EVENTS or \
                type_code in (ROTATE_EVENT, STOP_EVENT):
            result.add(offset)
        if type_code in (FORMAT_DESCRIPTION_EVENT, PREVIOUS_GTIDS_LOG_EVENT,
                         ROTATE_EVENT, STOP_EVENT):
            result.add(offset + size)
    if events:
        offset, type_code, size = events[-1]
        end = offset + size
        # the end of a complete transaction at the end of the file
        result.add(end)
    return result


def without_closing_rotate(data: bytes) -> "bytes | None":
    """The file without the ROTATE event that closes it, or None if its last
    event is not a ROTATE."""
    events = parse_events(data)
    if not events:
        return None
    offset, type_code, size = events[-1]
    if type_code != ROTATE_EVENT or offset + size != len(data):
        return None
    return data[:offset]


def holds_transactions(data: bytes) -> bool:
    return any(type_code in TRANSACTION_START_EVENTS
               for _, type_code, _ in parse_events(data))


def transactions_of(data: bytes) -> list:
    """The complete transactions of a binlog file, each a tuple of its
    events as (type code, body without the common header and the checksum),
    for comparing a storage written in rewrite mode with the source: rewrite
    mode (mandatory in GTID mode since PBS-80 / PBS-98) keeps every
    transaction event but writes its own files, so positions, checksums and
    the logical timestamps of GTID events differ. A GTID_LOG event is
    reduced to its UUID and GNO; ANONYMOUS_GTID_LOG and GTID_TAGGED_LOG
    events to their type. Callers pass data that ends at a transaction
    boundary (a stored file cut at its metadata size, or a server file)."""
    result = []
    current = None
    events = parse_events(data)
    for index, (offset, type_code, size) in enumerate(events):
        body = data[offset + COMMON_HEADER_SIZE:offset + size - CHECKSUM_SIZE]
        if type_code in TRANSACTION_START_EVENTS:
            if current is not None:
                result.append(tuple(current))
            if type_code == GTID_LOG_EVENT:
                body = body[1:25]
            else:
                body = b""
            current = [(type_code, body)]
        elif type_code in (ROTATE_EVENT, STOP_EVENT, FORMAT_DESCRIPTION_EVENT,
                           PREVIOUS_GTIDS_LOG_EVENT):
            if current is not None:
                result.append(tuple(current))
                current = None
        elif current is not None:
            current.append((type_code, body))
    if current is not None:
        result.append(tuple(current))
    return result


def ticket_14_skippable(name: str) -> bool:
    """With --tolerate-ticket-14: a server binlog without transactions,
    which a GTID-mode resume never receives (ticket 14, PBS-80)."""
    return TOLERATE_TICKET_14 and \
        not holds_transactions(SERVER.binlog_as_sent(name))


def expected_index(indexed: list, server_names: list) -> list:
    """The server's binlogs that 'binlog.index' must list (as a prefix after
    any step, in full after a complete fetch): all of them, or with
    --tolerate-ticket-14, without the binlogs before the last indexed one
    that hold no transactions and are not indexed."""
    if not TOLERATE_TICKET_14 or not indexed or \
            indexed[-1] not in server_names:
        return server_names
    last = server_names.index(indexed[-1])
    skipped = [name for name in server_names[:last]
               if name not in indexed and ticket_14_skippable(name)]
    TICKET_14_HITS["skipped_binlog"] += len(skipped)
    return [name for name in server_names if name not in skipped]


# ---------------------------------------------------------------------------
# binlog_server
# ---------------------------------------------------------------------------

class S3Storage:
    """A prefix in a bucket of an S3-compatible server whose objects are
    files under 'bucket_dir'."""

    def __init__(self, endpoint: str, bucket: str, bucket_dir: Path,
                 access_key: str, secret_key: str, prefix: str):
        self.endpoint = endpoint
        self.bucket = bucket
        self.bucket_dir = bucket_dir
        self.access_key = access_key
        self.secret_key = secret_key
        self.prefix = prefix

    def uri(self) -> str:
        quote = lambda text: urllib.parse.quote(text, safe="")
        return (f"http://{quote(self.access_key)}:{quote(self.secret_key)}@"
                f"{self.endpoint}/{self.bucket}/{self.prefix}")


class FaultProxy:
    """The control interface of s3_fault_proxy.py."""

    def __init__(self, control_url: str):
        self.control_url = control_url

    def set_rules(self, rules: list) -> None:
        request = urllib.request.Request(
            self.control_url, data=json.dumps({"rules": rules}).encode(),
            method="PUT")
        with urllib.request.urlopen(request, timeout=10) as response:
            response.read()

    def stats(self) -> dict:
        with urllib.request.urlopen(self.control_url, timeout=10) as response:
            return json.loads(response.read())


class BinlogServer:
    def __init__(self, binary: Path, workdir: Path, port: int,
                 gtid_mode: bool, s3: "S3Storage | None" = None):
        self.binary = binary
        self.workdir = workdir
        self.port = port
        self.gtid_mode = gtid_mode
        self.s3 = s3
        stop_leftover_processes(workdir)
        # where the storage objects can be read as files
        self.storage = (s3.bucket_dir / s3.prefix if s3 is not None else
                        workdir / "storage")
        self.config_path = workdir / "binsrv.json"
        self.log_path = workdir / "binsrv.log"
        # the instance's local settings (its instance_id, PBS-41) and the
        # telemetry reports of pull, kept in the work directory
        self.local_settings = workdir / "local_settings"
        self.telemetry = workdir / "telemetry"
        self.checkpoint_size = None
        self.checkpoint_interval = None
        # connection settings (the network fault tests shorten them)
        self.connect_timeout = 20
        self.read_timeout = 60
        self.idle_time = 1
        # rewrite mode (GTID mode): small enough that the harnesses' workloads
        # make PBS rotate on its own
        self.rewrite_file_size = "64K"

    def reset(self):
        self.workdir.mkdir(parents=True, exist_ok=True)
        # a bucket mounted with rclone (s3_compat_servers.sh) can list an
        # object a moment late, so a removal can find the directory not
        # empty, and some servers (SeaweedFS) keep an emptied directory
        for _ in range(10):
            shutil.rmtree(self.storage, ignore_errors=True)
            if not self.storage.exists() or not any(self.storage.iterdir()):
                break
            time.sleep(0.5)
        self.storage.mkdir(parents=True, exist_ok=True)
        if any(self.storage.iterdir()):
            raise RuntimeError(f"cannot empty the storage {self.storage}")
        if self.s3 is not None:
            shutil.rmtree(self.workdir / "s3-buffer", ignore_errors=True)
        self.log_path.unlink(missing_ok=True)
        self.checkpoint_size = None
        self.checkpoint_interval = None

    def write_config(self):
        if self.s3 is not None:
            storage = {"backend": "s3", "uri": self.s3.uri(),
                       "fs_buffer_directory": str(self.workdir / "s3-buffer")}
        else:
            storage = {"backend": "file", "uri": f"file://{self.storage}"}
        if self.checkpoint_size is not None:
            storage["checkpoint_size"] = self.checkpoint_size
        if self.checkpoint_interval is not None:
            storage["checkpoint_interval"] = self.checkpoint_interval
        self.local_settings.mkdir(parents=True, exist_ok=True)
        self.telemetry.mkdir(parents=True, exist_ok=True)
        config = {
            "instance": {"local_settings_path": str(self.local_settings)},
            "logger": {"level": "info", "file": str(self.log_path)},
            "connection": {
                "host": "127.0.0.1", "port": self.port,
                "user": REPLICATION_USER, "password": REPLICATION_PASSWORD,
                "connect_timeout": self.connect_timeout,
                "read_timeout": self.read_timeout,
                "write_timeout": 60},
            "replication": {
                "server_id": 4242, "idle_time": self.idle_time,
                "verify_checksum": True,
                "mode": "gtid" if self.gtid_mode else "position",
                # since PBS-80 / PBS-98 GTID mode requires rewrite mode;
                # the base name keeps the source's 'binlog' names
                **({"rewrite": {"base_file_name": BINLOG_BASE_NAME,
                                "file_size": self.rewrite_file_size}}
                   if self.gtid_mode else {})},
            "replication_source": {
                "port": 0xFFFF, "server_id": 142,
                "server_uuid": "00000000-0000-0000-0000-00000000008e",
                "read_timeout": 60, "write_timeout": 60,
                "require_secure_transport": False,
                "authentication": {
                    "user": "unused", "password": "unused",
                    "plugin": "caching_sha2_password"}},
            "storage": storage,
            "telemetry": {"path": str(self.telemetry)},
        }
        self.config_path.write_text(json.dumps(config, indent=2))

    def start_fetch(self, extra_environment: "dict | None" = None
                    ) -> subprocess.Popen:
        self.write_config()
        # outside EC2 the AWS SDK would otherwise spend seconds on instance
        # metadata lookups every time the S3 storage is created
        environment = dict(os.environ, AWS_EC2_METADATA_DISABLED="true",
                           **(extra_environment or {}))
        return subprocess.Popen(
            [str(self.binary), "fetch", str(self.config_path)],
            stdout=subprocess.DEVNULL, stderr=subprocess.PIPE,
            env=environment)

    def stored_data_size(self) -> int:
        total = 0
        for path in self.storage.iterdir():
            if path.name.startswith(BINLOG_BASE_NAME + ".") and \
                    path.suffix not in (".json", ".index", ".tmp"):
                total += path.stat().st_size
        return total

    def indexed_binlogs(self) -> list:
        index = self.storage / "binlog.index"
        if not index.exists():
            return []
        return [Path(line).name for line in index.read_text().splitlines()
                if line]

    def log_tail(self, lines: int = 15) -> str:
        if not self.log_path.exists():
            return "<no log>"
        return "\n".join(self.log_path.read_text(
            errors="replace").splitlines()[-lines:])


# ---------------------------------------------------------------------------
# the state machine
# ---------------------------------------------------------------------------

# set up once per run by main()
SERVER: MySQLServer = None
BINSRV: BinlogServer = None
FAULTS: "FaultProxy | None" = None
FAULT_LOG: "Path | None" = None
FSFAULT_LIB: "Path | None" = None

# file system faults: the storage files they target, as fsfault match /
# exclude substrings
DISK_TARGETS = {
    "binlog data": ("binlog.0", ".json"),
    "binlog metadata": (".json", "metadata.json"),
    "binlog index": ("binlog.index", ""),
    "storage metadata": ("metadata.json", ""),
}
disk_fault_rules = st.fixed_dictionaries({
    "op": st.sampled_from(["open", "write", "fsync", "rename", "truncate"]),
    "target": st.sampled_from(sorted(DISK_TARGETS)),
    "nth": st.one_of(st.integers(1, 3), st.integers(1, 8)),
    "count": st.sampled_from([1, 2, 1000]),
    "errno": st.sampled_from(["ENOSPC", "EIO"]),
})


def describe_failure(error: Exception, limit: int = 1500) -> str:
    """A failure for a JSON result line: its first line and the end of the
    rest (where a binlog_server log tail has its error), within 'limit'."""
    text = f"{type(error).__name__}: {error}"
    if len(text) <= limit:
        return text
    head, _, rest = text.partition("\n")
    head = head[:limit // 3]
    return head + "\n...\n" + rest[-(limit - len(head) - 5):]


def fsfault_rule(fault: dict) -> str:
    match, exclude = DISK_TARGETS[fault["target"]]
    rule = (f"op={fault['op']},match={match},nth={fault['nth']},"
            f"count={fault['count']},errno={fault['errno']}")
    return rule + (f",exclude={exclude}" if exclude else "")


def fetch_with_disk_fault_once(fault: dict, log: Path) -> tuple:
    """Runs fetch with one file system fault; returns (exit code, how many
    failures were injected)."""
    before = len(log.read_text().splitlines()) if log.exists() else 0
    process = BINSRV.start_fetch({
        "LD_PRELOAD": str(FSFAULT_LIB), "FSFAULT_ROOT": str(BINSRV.storage),
        "FSFAULT_RULES": fsfault_rule(fault), "FSFAULT_LOG": str(log)})
    try:
        _, stderr = process.communicate(timeout=FETCH_TIMEOUT_SECONDS)
    except subprocess.TimeoutExpired:
        process.kill()
        process.communicate()
        raise Failure(f"fetch did not finish in {FETCH_TIMEOUT_SECONDS} s "
                      f"with disk fault {fault}\n{BINSRV.log_tail()}")
    after = len(log.read_text().splitlines()) if log.exists() else 0
    if process.returncode not in (0, 1):
        raise Failure(f"fetch exited with {process.returncode} with disk "
                      f"fault {fault} ({after - before} failure(s) "
                      f"injected)\n{stderr.decode(errors='replace')[-2000:]}"
                      f"\n{BINSRV.log_tail()}")
    return process.returncode, after - before

fault_rules = st.fixed_dictionaries({
    "action": st.sampled_from(["error500", "error503", "reset_before",
                               "reset_after", "stall", "truncate_body"]),
    "method": st.sampled_from(["*", "PUT", "GET", "DELETE"]),
    "match": st.sampled_from(["", "binlog.index", ".json", "binlog.0",
                              "metadata.json"]),
    # a fetch makes only a few requests of each kind, so mostly the first
    # ones; up to 6 consecutive requests outlasts the SDK's retries
    "nth": st.one_of(st.integers(1, 3), st.integers(1, 8)),
    "count": st.one_of(st.integers(1, 2), st.integers(3, 6)),
    "seconds": st.sampled_from([1, 3, 8]),
})

transactions = st.lists(
    st.fixed_dictionaries({
        # mostly small rows, sometimes large ones, rarely one above the 16 MB
        # packet limit
        "rows": st.lists(
            st.integers(0, 30).flatmap(
                lambda kind: st.just(17 * 1024 * 1024) if kind == 0 else
                st.integers(2000, 200_000) if kind < 6 else
                st.integers(0, 2000)),
            min_size=1, max_size=4),
        "ddl": st.booleans(),
    }),
    min_size=1, max_size=6)


def workload_sql(transaction_list: list) -> list:
    statements = []
    for index, transaction in enumerate(transaction_list):
        if transaction["ddl"]:
            statements.append(
                f"CREATE TABLE IF NOT EXISTS qa.d{index} (x INT); "
                f"DROP TABLE qa.d{index};")
        rows = ", ".join(
            f"(REPEAT(CHAR({65 + (size % 26)}), {size}))"
            for size in transaction["rows"])
        statements.append(f"BEGIN; INSERT INTO qa.t (payload) VALUES {rows}; "
                          f"COMMIT;")
    return statements


class FetchCrashMachine(RuleBasedStateMachine):
    @initialize()
    def start_from_scratch(self):
        SERVER.reset()
        BINSRV.reset()
        self.steps = []

    def note(self, text: str):
        self.steps.append(text)

    @rule(transaction_list=transactions)
    def run_workload(self, transaction_list):
        self.note(f"workload {transaction_list}")
        for statement in workload_sql(transaction_list):
            SERVER.sql(statement)

    @rule()
    def flush_binary_logs(self):
        self.note("FLUSH BINARY LOGS")
        SERVER.sql("FLUSH BINARY LOGS")

    @rule(checkpoint_size=st.sampled_from([None, "1", "4K", "64K", "1M"]),
          checkpoint_interval=st.sampled_from([None, "1s"]))
    def change_checkpoints(self, checkpoint_size, checkpoint_interval):
        self.note(f"checkpoints size={checkpoint_size} "
                  f"interval={checkpoint_interval}")
        BINSRV.checkpoint_size = checkpoint_size
        BINSRV.checkpoint_interval = checkpoint_interval

    @rule()
    def fetch_to_the_end(self):
        self.note("fetch to the end")
        process = BINSRV.start_fetch()
        try:
            _, stderr = process.communicate(timeout=FETCH_TIMEOUT_SECONDS)
        except subprocess.TimeoutExpired:
            process.kill()
            process.communicate()
            raise Failure("fetch did not finish in "
                          f"{FETCH_TIMEOUT_SECONDS} s\n{BINSRV.log_tail()}")
        if process.returncode != 0:
            raise Failure(f"fetch exited with {process.returncode}\n"
                          f"{stderr.decode(errors='replace')[-2000:]}\n"
                          f"{BINSRV.log_tail()}")
        self.check_complete_copy()

    @precondition(lambda self: FAULTS is not None)
    @rule(fault=fault_rules, transaction_list=transactions)
    def fetch_with_fault(self, fault, transaction_list):
        self.note(f"fetch with fault {fault} after workload "
                  f"{transaction_list}")
        for statement in workload_sql(transaction_list):
            SERVER.sql(statement)
        FAULTS.set_rules([fault])
        try:
            process = BINSRV.start_fetch()
            try:
                _, stderr = process.communicate(
                    timeout=FETCH_TIMEOUT_SECONDS)
            except subprocess.TimeoutExpired:
                process.kill()
                process.communicate()
                raise Failure(f"fetch did not finish in "
                              f"{FETCH_TIMEOUT_SECONDS} s with fault "
                              f"{fault}\n{BINSRV.log_tail()}")
            applied = FAULTS.stats()["rules"][0]["applied"]
        finally:
            FAULTS.set_rules([])
        if FAULT_LOG is not None:
            with FAULT_LOG.open("a") as log:
                log.write(json.dumps({"fault": fault, "applied": applied,
                                      "exit": process.returncode}) + "\n")
        if process.returncode not in (0, 1):
            raise Failure(f"fetch exited with {process.returncode} with "
                          f"fault {fault} (applied {applied} time(s))\n"
                          f"{stderr.decode(errors='replace')[-2000:]}\n"
                          f"{BINSRV.log_tail()}")

    @precondition(lambda self: FSFAULT_LIB is not None)
    @rule(fault=disk_fault_rules, transaction_list=transactions)
    def fetch_with_disk_fault(self, fault, transaction_list):
        self.note(f"fetch with disk fault {fault} after workload "
                  f"{transaction_list}")
        for statement in workload_sql(transaction_list):
            SERVER.sql(statement)
        exit_code, injected = fetch_with_disk_fault_once(
            fault, BINSRV.workdir / "fsfault.log")
        if FAULT_LOG is not None:
            with FAULT_LOG.open("a") as log:
                log.write(json.dumps({"fault": fault, "applied": injected,
                                      "exit": exit_code}) + "\n")

    @rule(kill_after_bytes=st.integers(0, 400_000),
          transaction_list=transactions)
    def fetch_and_kill(self, kill_after_bytes, transaction_list):
        self.note(f"fetch killed after {kill_after_bytes} bytes during "
                  f"workload {transaction_list}")
        start_size = BINSRV.stored_data_size()
        process = BINSRV.start_fetch()
        workload_error = []

        def workload():
            try:
                for statement in workload_sql(transaction_list):
                    SERVER.sql(statement)
            except Exception as error:  # reported after the kill
                workload_error.append(error)

        thread = threading.Thread(target=workload)
        thread.start()
        deadline = time.monotonic() + KILL_TIMEOUT_SECONDS
        while (process.poll() is None and time.monotonic() < deadline and
               BINSRV.stored_data_size() - start_size < kill_after_bytes):
            time.sleep(0.005)
        if process.poll() is None:
            process.send_signal(signal.SIGKILL)
        process.communicate()
        thread.join()
        if workload_error:
            raise workload_error[0]

    @invariant()
    def storage_holds_prefixes(self):
        if not hasattr(self, "steps"):
            return
        if BINSRV.gtid_mode:
            FetchCrashMachine.rewrite_storage_holds_prefix(complete=False)
            return
        indexed = BINSRV.indexed_binlogs()
        server_names = SERVER.binlog_names()
        expected = expected_index(indexed, server_names)
        if indexed != expected[:len(indexed)]:
            raise Failure(f"binlog.index lists {indexed}, the server has "
                          f"{server_names}")
        for name in indexed:
            stored_path = BINSRV.storage / name
            if not stored_path.exists():
                raise Failure(f"{name} is in binlog.index but not stored")
            stored = stored_path.read_bytes()
            source = SERVER.binlog_as_sent(name)
            if source[:len(stored)] != stored:
                mismatch = next(i for i in range(len(stored))
                                if i >= len(source) or stored[i] != source[i])
                raise Failure(f"{name}: the stored file ({len(stored)} bytes) "
                              f"differs from the server's ({len(source)} "
                              f"bytes) at byte {mismatch}")
            # after a crash the last binlog may hold a partial transaction
            # until the next start truncates it to the size in its metadata,
            # so the metadata size is what must be at a transaction boundary
            metadata_path = BINSRV.storage / (name + ".json")
            size = len(stored)
            if metadata_path.exists():
                size = json.loads(metadata_path.read_text())["size"]
            if size > len(stored):
                raise Failure(f"{name}: the metadata size {size} is beyond "
                              f"the stored file ({len(stored)} bytes)")
            if size not in transaction_boundaries(source):
                raise Failure(f"{name}: the metadata size {size} is not at a "
                              f"transaction boundary of the server's file")

    @staticmethod
    def rewrite_storage_holds_prefix(complete: bool):
        """GTID mode (always rewrite mode since PBS-80 / PBS-98): PBS writes
        its own binlog files, so the stored transactions, read from every
        indexed binlog up to its metadata size, must be the first
        transactions of the server's binlogs, or all of them after a
        complete fetch; and every metadata size must be at a transaction
        boundary of the stored file."""
        stored = []
        for name in BINSRV.indexed_binlogs():
            stored_path = BINSRV.storage / name
            if not stored_path.exists():
                raise Failure(f"{name} is in binlog.index but not stored")
            data = stored_path.read_bytes()
            size = len(data)
            metadata_path = BINSRV.storage / (name + ".json")
            if metadata_path.exists():
                size = json.loads(metadata_path.read_text())["size"]
            if size > len(data):
                raise Failure(f"{name}: the metadata size {size} is beyond "
                              f"the stored file ({len(data)} bytes)")
            if size not in transaction_boundaries(data):
                raise Failure(f"{name}: the metadata size {size} is not at a "
                              f"transaction boundary of the stored file")
            stored += transactions_of(data[:size])
        source = []
        for name in SERVER.binlog_names():
            source += transactions_of(SERVER.binlog_as_sent(name))
        if complete and stored != source:
            raise Failure(f"after a complete fetch the storage holds "
                          f"{len(stored)} transactions, the server "
                          f"{len(source)}; first difference at transaction "
                          f"{next((i for i in range(min(len(stored), len(source))) if stored[i] != source[i]), min(len(stored), len(source)))}")
        if stored != source[:len(stored)]:
            index = next(i for i in range(len(stored))
                         if i >= len(source) or stored[i] != source[i])
            raise Failure(f"stored transaction {index} of {len(stored)} "
                          f"differs from the server's ({len(source)} "
                          f"transactions)")

    def check_complete_copy(self):
        if BINSRV.gtid_mode:
            FetchCrashMachine.rewrite_storage_holds_prefix(complete=True)
            return
        server_names = SERVER.binlog_names()
        indexed = BINSRV.indexed_binlogs()
        expected = expected_index(indexed, server_names)
        if indexed != expected:
            raise Failure(f"after a complete fetch binlog.index lists "
                          f"{indexed}, the server has {server_names}")
        for name in indexed:
            stored = (BINSRV.storage / name).read_bytes()
            source = SERVER.binlog_as_sent(name)
            # the storage writes the preamble (FORMAT_DESCRIPTION,
            # PREVIOUS_GTIDS_LOG) of a binlog together with its first
            # transaction, so the binlog being written holds only the magic
            # as long as it has no transactions
            if name == server_names[-1] and stored == BINLOG_MAGIC and \
                    not any(type_code in TRANSACTION_START_EVENTS for
                            _, type_code, _ in parse_events(source)):
                continue
            if stored != source and TOLERATE_TICKET_14 and \
                    name != server_names[-1] and \
                    stored == without_closing_rotate(source):
                TICKET_14_HITS["missing_rotate"] += 1
                continue
            if stored == BINLOG_MAGIC and TOLERATE_TICKET_14 and \
                    name != server_names[-1] and \
                    not holds_transactions(source):
                TICKET_14_HITS["magic_only_binlog"] += 1
                continue
            if stored != source:
                mismatch = next((i for i in range(min(len(stored),
                                                      len(source)))
                                 if stored[i] != source[i]),
                                min(len(stored), len(source)))
                raise Failure(f"after a complete fetch {name} has "
                              f"{len(stored)} bytes, the server's "
                              f"{len(source)} bytes, first difference at "
                              f"byte {mismatch}")

    def teardown(self):
        if getattr(self, "steps", None) is not None:
            (BINSRV.workdir / "last_steps.txt").write_text(
                "\n".join(self.steps) + "\n")


def main():
    global SERVER, BINSRV, FAULTS, FAULT_LOG, FSFAULT_LIB, TOLERATE_TICKET_14
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    parser.add_argument("--mysql-basedir", type=Path, required=True)
    parser.add_argument("--binsrv", type=Path, required=True)
    parser.add_argument("--mode", choices=["gtid", "position"],
                        required=True)
    parser.add_argument("--workdir", type=Path, required=True)
    parser.add_argument("--port", type=int, default=23306)
    parser.add_argument("--examples", type=int, default=20)
    parser.add_argument("--steps", type=int, default=10)
    parser.add_argument("--storage", choices=["file", "s3"], default="file")
    parser.add_argument("--s3-endpoint", default="127.0.0.1:9000",
                        help="host:port binlog_server connects to")
    parser.add_argument("--s3-bucket", default="pbs-mtr")
    parser.add_argument("--s3-bucket-dir", type=Path,
                        help="the directory holding the bucket's objects")
    parser.add_argument("--s3-access-key", default="pbsaccesskey")
    parser.add_argument("--s3-secret-key", default="pbs/secret+key=1")
    parser.add_argument("--s3-fault-control",
                        help="control URL of s3_fault_proxy.py, enables the "
                             "fault step")
    parser.add_argument("--fsfault-lib", type=Path,
                        help="the fsfault LD_PRELOAD library, enables the "
                             "disk fault step (file storage only)")
    parser.add_argument("--tolerate-ticket-14", action="store_true",
                        help="GTID mode: accept a closed binlog stored "
                             "without its closing ROTATE and missing binlogs "
                             "without transactions (ticket 14, PBS-80)")
    args = parser.parse_args()

    gtid_mode = args.mode == "gtid"
    if args.tolerate_ticket_14 and not gtid_mode:
        parser.error("--tolerate-ticket-14 needs --mode gtid")
    TOLERATE_TICKET_14 = args.tolerate_ticket_14
    if args.fsfault_lib is not None:
        if args.storage != "file":
            parser.error("--fsfault-lib needs --storage file")
        FSFAULT_LIB = args.fsfault_lib.expanduser().resolve()
        FAULT_LOG = args.workdir / "fault_outcomes.jsonl"
    args.workdir.mkdir(parents=True, exist_ok=True)
    SERVER = MySQLServer(args.mysql_basedir.expanduser(),
                         args.workdir / "mysql", args.port, gtid_mode)
    s3 = None
    if args.storage == "s3":
        if args.s3_bucket_dir is None:
            parser.error("--storage s3 needs --s3-bucket-dir")
        s3 = S3Storage(args.s3_endpoint, args.s3_bucket,
                       args.s3_bucket_dir.expanduser(), args.s3_access_key,
                       args.s3_secret_key,
                       f"crash-test-{args.mode}-{os.getpid()}")
        if args.s3_fault_control:
            FAULTS = FaultProxy(args.s3_fault_control)
            FAULTS.set_rules([])
            FAULT_LOG = args.workdir / "fault_outcomes.jsonl"
    BINSRV = BinlogServer(args.binsrv.expanduser(), args.workdir / "binsrv",
                          args.port, gtid_mode, s3)
    SERVER.start()
    try:
        test_settings = settings(
            max_examples=args.examples, stateful_step_count=args.steps,
            deadline=None, suppress_health_check=list(HealthCheck),
            database=DirectoryBasedExampleDatabase(
                str(args.workdir / "hypothesis-db")),
            derandomize=False, print_blob=True,
            phases=[Phase.explicit, Phase.reuse, Phase.generate,
                    Phase.shrink])
        run_state_machine_as_test(FetchCrashMachine, settings=test_settings)
        print(f"OK: {args.examples} examples in {args.mode} mode, "
              f"{args.storage} storage")
        return 0
    finally:
        if TOLERATE_TICKET_14:
            print(f"ticket 14 (PBS-80) accepted: {TICKET_14_HITS['missing_rotate']} "
                  f"binlog(s) without their closing ROTATE, "
                  f"{TICKET_14_HITS['skipped_binlog']} binlog(s) without "
                  f"transactions skipped, "
                  f"{TICKET_14_HITS['magic_only_binlog']} such binlog(s) "
                  f"stored as the magic only (counted per check)")
        SERVER.stop()


if __name__ == "__main__":
    sys.exit(main())
