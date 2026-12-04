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

"""Runs 'binlog_server fetch' over binlogs made of less common event types.

The crash test (fetch_crash_test.py) only writes plain row-based
transactions. A source produces several other kinds of event that the
collector has to place into transactions and checkpoint at the right
boundaries. This test drives each kind, then checks the storage with the
helpers of fetch_crash_test.py:

  compression      - binlog_transaction_compression=ON (TRANSACTION_PAYLOAD
                     events that wrap a whole transaction);
  minimal_row_image- binlog_row_image=MINIMAL, with UPDATE and DELETE;
  partial_json     - binlog_row_value_options=PARTIAL_JSON (PARTIAL_UPDATE_
                     ROWS events from JSON_SET);
  xa               - XA transactions (XA PREPARE / XA COMMIT, each its own
                     transaction with an XA_PREPARE_LOG event);
  tagged_gtid      - tagged GTIDs (GTID_TAGGED_LOG events, MySQL 8.4+);
  rows_query       - binlog_rows_query_log_events=ON (a ROWS_QUERY event
                     before the row events), query texts around the 255-byte
                     length byte and up to 60 KB of 4-byte characters;
  row_metadata_full- binlog_row_metadata=FULL (TABLE_MAP events with column
                     names, signedness, charsets, ENUM / SET strings, SRIDs,
                     primary key and visibility), a 200-column table with
                     long names and invisible columns;
  load_data        - LOAD DATA LOCAL INFILE in statement format: 2 MB files,
                     BEGIN_LOAD_QUERY + ~120 APPEND_BLOCK + EXECUTE_LOAD_QUERY
                     events, an EXECUTE_LOAD_QUERY with error code 1242 (a
                     MyISAM load that fails half way), and a DELETE_FILE
                     event (a MyISAM load that fails at its first row);
  load_data_mixed  - the same loads in MIXED format, which logs them as rows;
  incident         - INCIDENT (LOST_EVENTS) events: a MyISAM write that does
                     not fit max_binlog_stmt_cache_size is applied but not
                     logged, the server logs an INCIDENT (with a GTID of its
                     own in GTID mode) and rotates;
  gipk             - sql_generate_invisible_primary_key=ON tables (the
                     invisible my_row_id in every row event), also with
                     binlog_row_image=MINIMAL;
  stmt_vars        - statement format with user variables, AUTO_INCREMENT,
                     LAST_INSERT_ID() and RAND() (USER_VAR, INTVAR and RAND
                     events inside the transaction, before its Query).

A workload entry that is a lone 'SET SESSION <variable> = <value>;' applies
to the rest of that workload: each statement runs in a new client session,
so the runner repeats the settings before every later statement (before
this, those settings were lost and the kinds that rely on them ran with the
server's defaults).

For each kind: a full fetch must produce a byte-identical copy of the
source's binlogs (check_complete_copy); then 'fetch' is killed mid-stream
and resumed, three times, after the storage grew by different amounts, and
each time the storage must stay a prefix ending at a transaction boundary
and heal to an exact copy - this is what exercises the collector's boundary
detection for the event type. fetch logs every event it receives (trace
level) during these runs: 'kill_tails' lists, per kill, the event types it
had received of an event group still incomplete when it was killed
(fewer bytes than the GTID event's transaction_length; null: the kill fell
between groups), and 'kill_inside_group' is whether any kill did. GTID mode (the default) or position mode (--mode).

A non-zero exit means one kind of event was stored wrong. Example:

  PYTHONPATH=~/ws/qa/pylib python3 event_variety_test.py \\
    --mysql-basedir ~/ws/dist/mysql-8.4.8-linux-glibc2.28-x86_64-minimal \\
    --binsrv ~/ws/percona-binlog-server-build-asan_gcc14/binlog_server \\
    --workdir ~/ws/qa/variety
"""

import argparse
import itertools
import json
import re
import signal
import subprocess
import sys
import threading
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

import fetch_crash_test as harness  # noqa: E402

# a payload big enough that a handful of transactions cross the 64 KiB
# max-binlog-size, so there are several binlogs and a real resume
BLOB = "REPEAT('abcdef1234567890', 3000)"  # ~48 KiB, compresses well
# where the LOAD DATA files are written (set by main(), or by a harness
# that imports this module)
WORKDIR: Path = None
# kill/resume rounds: SIGKILL once the storage grew by this many bytes
KILL_AFTER_BYTES = (20_000, 70_000, 300_000)
EVENT_NAMES = {2: "QUERY", 4: "ROTATE", 5: "INTVAR", 9: "APPEND_BLOCK",
               11: "DELETE_FILE", 13: "RAND", 14: "USER_VAR",
               15: "FORMAT_DESCRIPTION", 16: "XID", 17: "BEGIN_LOAD_QUERY",
               18: "EXECUTE_LOAD_QUERY", 19: "TABLE_MAP", 26: "INCIDENT",
               29: "ROWS_QUERY", 30: "WRITE_ROWS", 31: "UPDATE_ROWS",
               32: "DELETE_ROWS", 33: "GTID", 34: "ANONYMOUS_GTID",
               35: "PREVIOUS_GTIDS", 38: "XA_PREPARE", 39: "PARTIAL_UPDATE",
               40: "TRANSACTION_PAYLOAD", 42: "GTID_TAGGED"}


# ---------------------------------------------------------------------------
# running a workload
# ---------------------------------------------------------------------------

class Expect:
    """A statement that must fail with MySQL error 'code' (the client's
    'ERROR <code>'), such as a LOAD DATA stopped half way."""

    def __init__(self, code: int, statement: str):
        self.code = code
        self.statement = statement


class Load:
    """LOAD DATA LOCAL INFILE of a generated tab-separated file: 'rows'
    rows (id, text), 'table' the target, 'tail' what follows the table name
    (column list, SET clause), 'fail' the MySQL error the load must end with
    (None: it must succeed)."""

    def __init__(self, name: str, table: str, rows: int, tail: str = "",
                 replace: str = "", fail: "int | None" = None,
                 first: int = 1):
        self.name = name
        self.table = table
        self.rows = rows
        self.tail = tail
        self.replace = replace
        self.fail = fail
        self.first = first

    def statement(self) -> str:
        path = WORKDIR / f"load-{self.name}-{self.rows}.tsv"
        if not path.exists():
            with path.open("w", encoding="utf-8") as data:
                for row in range(self.first, self.first + self.rows):
                    # ~65 bytes a row, multibyte characters and an escaped
                    # tab inside the text
                    data.write(f"{row}\trow {row} \u017e\u0161\u4e2d"
                               f"\U0001F600 \\t {'x' * (row % 40)}\n")
        return (f"LOAD DATA LOCAL INFILE '{path}' {self.replace} INTO TABLE "
                f"{self.table} CHARACTER SET utf8mb4 {self.tail};")


SESSION_SET = re.compile(r"^SET SESSION (\w+) = ([^;]+);$")


def client(server, statements: str) -> subprocess.CompletedProcess:
    """'statements' through the mysql client with LOCAL INFILE enabled."""
    return subprocess.run(
        [str(server.basedir / "bin" / "mysql"), "--no-defaults",
         f"--socket={server.socket}", "-uroot", "-N", "-B",
         "--local-infile=1", "--max-allowed-packet=64M", "-e", statements],
        capture_output=True, text=True)


def run_sql(source, statements: list):
    """Runs a workload. A lone 'SET SESSION <variable> = <value>;' entry
    holds for the rest of the workload: it is repeated before every later
    statement, each of which runs in a client session of its own."""
    session = {}
    for statement in statements:
        prefix = "".join(f"SET SESSION {name} = {value}; "
                         for name, value in session.items())
        if isinstance(statement, str):
            match = SESSION_SET.match(statement.strip())
            if match:
                session[match.group(1)] = match.group(2)
            source.sql(prefix + statement)
            continue
        if isinstance(statement, Load):
            text = statement.statement()
            code = statement.fail
        else:
            text, code = statement.statement, statement.code
        result = client(source, prefix + text)
        if code is None and result.returncode != 0:
            raise RuntimeError(f"SQL failed: {result.stderr.strip()}\n"
                               f"{text[:300]}")
        if code is not None and f"ERROR {code} " not in result.stderr:
            raise RuntimeError(f"expected error {code}, got exit "
                               f"{result.returncode}: "
                               f"{result.stderr.strip()[:300]}\n{text[:300]}")


def plain(count: int) -> list:
    return [f"BEGIN; INSERT INTO qa.t (payload) VALUES ({BLOB}); COMMIT;"
            for _ in range(count)]


def compression(count: int) -> list:
    return ["SET SESSION binlog_transaction_compression = ON;"] + plain(count)


def minimal_row_image(count: int) -> list:
    statements = ["SET SESSION binlog_row_image = MINIMAL;"]
    for index in range(count):
        statements.append(
            f"BEGIN; INSERT INTO qa.t (payload) VALUES ({BLOB}); "
            f"UPDATE qa.t SET payload = {BLOB} WHERE id = LAST_INSERT_ID(); "
            f"COMMIT;")
        if index % 3 == 2:
            statements.append("DELETE FROM qa.t ORDER BY id LIMIT 1;")
    return statements


def partial_json(count: int) -> list:
    statements = [
        "CREATE TABLE IF NOT EXISTS qa.j (id INT UNSIGNED NOT NULL "
        "AUTO_INCREMENT PRIMARY KEY, doc JSON) ENGINE=InnoDB;",
        "SET SESSION binlog_row_value_options = PARTIAL_JSON;"]
    for _ in range(count):
        statements.append(
            "BEGIN; INSERT INTO qa.j (doc) VALUES "
            "(JSON_OBJECT('a', REPEAT('x', 2000), 'b', 1)); "
            "UPDATE qa.j SET doc = JSON_SET(doc, '$.b', "
            "REPEAT('y', 2000)) WHERE id = LAST_INSERT_ID(); COMMIT;")
    return statements


def xa(count: int) -> list:
    statements = []
    for index in range(count):
        xid = f"'variety_xa_{index}'"
        statements.append(
            f"XA START {xid}; INSERT INTO qa.t (payload) VALUES ({BLOB}); "
            f"XA END {xid}; XA PREPARE {xid}; XA COMMIT {xid};")
    return statements


def tagged_gtid(count: int) -> list:
    # tagged GTIDs: the server assigns an automatic GNO under the given tag
    statements = []
    for index in range(count):
        tag = "varietytag" if index % 2 == 0 else "othertag"
        statements.append(
            f"SET GTID_NEXT = 'AUTOMATIC:{tag}'; "
            f"BEGIN; INSERT INTO qa.t (payload) VALUES ({BLOB}); COMMIT; "
            f"SET GTID_NEXT = 'AUTOMATIC';")
    return statements


def multibyte(size: int) -> str:
    """'size' bytes of text, mostly 4-byte characters, as a string literal
    body."""
    text = "\U0001F600" * (size // 4) + "\u00e9" * ((size % 4) // 2)
    return text + "x" * (size - len(text.encode()))


def rows_query(count: int) -> list:
    # the ROWS_QUERY event stores the query's length in one byte: texts
    # around 255 bytes, and much longer ones
    statements = ["SET SESSION binlog_rows_query_log_events = ON;"]
    for index in range(count):
        size = (0, 180, 200, 201, 202, 60_000)[index % 6]
        statements.append(
            f"BEGIN; INSERT INTO qa.t (payload) VALUES (CONCAT({BLOB}, "
            f"'{multibyte(size)}')); UPDATE qa.t SET payload = "
            f"CONCAT(payload, '\u017e\u4e2d') WHERE id = LAST_INSERT_ID(); "
            f"COMMIT;")
    return statements


def wide_table_sql(table: str, columns: int = 200) -> str:
    """A table with 'columns' columns of long names and mixed types."""
    kinds = ["INT UNSIGNED", "BIGINT", "DECIMAL(20,6)",
             "VARCHAR(30) CHARACTER SET latin1",
             "VARCHAR(30) CHARACTER SET utf8mb4 COLLATE utf8mb4_bin",
             "ENUM('alpha','beta','\u017eeta')", "SET('x','y','\u4e2d')",
             "DATETIME(6)", "BLOB", "DOUBLE"]
    parts = [f"c{index:03d}_{'n' * 56} {kinds[index % len(kinds)]}"
             for index in range(columns)]
    return (f"CREATE TABLE IF NOT EXISTS {table} (id INT UNSIGNED NOT NULL AUTO_INCREMENT "
            f"PRIMARY KEY, {', '.join(parts)}) ENGINE=InnoDB;")


# keys of qa.meta: unique across the workloads of one run
META_KEYS = itertools.count()


def row_metadata_full(count: int) -> list:
    statements = [
        "SET GLOBAL binlog_row_metadata = FULL;",
        "CREATE TABLE IF NOT EXISTS qa.meta (a INT UNSIGNED NOT NULL, "
        "b VARCHAR(40) CHARACTER SET latin1 NOT NULL, "
        "c TINYINT, d ENUM('one','two','\u017eiv') DEFAULT 'one', "
        "e SET('r','g','\U0001F600'), "
        "f VARCHAR(100) CHARACTER SET utf8mb4 COLLATE utf8mb4_0900_as_cs, "
        "g CHAR(10) CHARACTER SET gbk, h GEOMETRY NOT NULL SRID 4326, "
        "i INT INVISIBLE DEFAULT 7, j JSON, k BIT(12), "
        "payload LONGBLOB, l BIGINT UNSIGNED INVISIBLE, "
        "PRIMARY KEY (b, a)) ENGINE=InnoDB;",
        wide_table_sql("qa.wide"),
    ]
    for _ in range(count):
        index = next(META_KEYS)
        statements.append(
            f"BEGIN; INSERT INTO qa.meta (a, b, c, d, e, f, g, h, i, j, k, "
            f"payload, l) VALUES ({index}, 'k{index}', -{index % 100}, "
            f"'\u017eiv', 'r,\U0001F600', 'F\u00e9{index}', '\u4e2d', "
            f"ST_SRID(POINT(45, {index % 90}), 4326), {index}, "
            f"JSON_OBJECT('i', {index}), b'101', {BLOB}, "
            f"18446744073709551615); "
            f"INSERT INTO qa.wide (c000_{'n' * 56}, c005_{'n' * 56}, "
            f"c008_{'n' * 56}) VALUES ({index}, 'beta', {BLOB}); "
            f"UPDATE qa.meta SET i = i + 1, e = 'g' WHERE a = {index}; "
            f"COMMIT;")
    statements.append("DELETE FROM qa.meta WHERE a % 3 = 0;")
    return statements


def load_tables(db: str) -> list:
    return [
        f"CREATE TABLE IF NOT EXISTS {db}.load_i (id INT PRIMARY KEY, "
        f"v VARCHAR(200) CHARACTER SET utf8mb4) ENGINE=InnoDB;",
        f"CREATE TABLE IF NOT EXISTS {db}.load_m (id INT PRIMARY KEY, "
        f"v VARCHAR(200) CHARACTER SET utf8mb4) ENGINE=MyISAM;",
        # loads into these stop at a row: the trigger's subquery returns two
        # rows (an error a LOCAL load does not turn into a warning)
        f"CREATE TABLE IF NOT EXISTS {db}.load_half (id INT PRIMARY KEY, "
        f"v VARCHAR(200) CHARACTER SET utf8mb4) ENGINE=MyISAM;",
        f"CREATE TRIGGER IF NOT EXISTS {db}.load_half_stop BEFORE INSERT ON "
        f"{db}.load_half FOR EACH ROW SET NEW.v = IF(NEW.id % 20000 = 0, "
        f"(SELECT 1 UNION SELECT 2), NEW.v);",
        f"CREATE TABLE IF NOT EXISTS {db}.load_none (id INT PRIMARY KEY, "
        f"v VARCHAR(200) CHARACTER SET utf8mb4) ENGINE=MyISAM;",
        f"CREATE TRIGGER IF NOT EXISTS {db}.load_none_stop BEFORE INSERT ON "
        f"{db}.load_none FOR EACH ROW SET NEW.v = IF(NEW.id % 30000 = 1, "
        f"(SELECT 1 UNION SELECT 2), NEW.v);",
    ]


def loads(count: int, fmt: str, db: str = "qa", rounds: int = 0) -> list:
    """LOAD DATA LOCAL of 30000-row (2 MB) files in 'fmt': a plain load,
    a REPLACE with a column list and SET clause, a MyISAM load, one that
    fails half way (error 1242 after 19999 rows: logged with that error
    code in statement format) and one that fails at its first row (in
    statement format: BEGIN_LOAD_QUERY, APPEND_BLOCKs, DELETE_FILE)."""
    statements = ["SET GLOBAL local_infile = ON;"] + load_tables(db) + [
        f"SET SESSION binlog_format = '{fmt}';"]
    filler = (f"BEGIN; INSERT INTO qa.t (payload) VALUES ({BLOB}); COMMIT;"
              if db == "qa" else None)
    for index in range(rounds or max(1, count // 3)):
        first = index * 30000 + 1
        name = f"{first}"
        statements += [filler] + [
            Load(name, f"{db}.load_i", 30000, first=first),
            Load(name, f"{db}.load_i", 30000, replace="REPLACE",
                 tail="FIELDS TERMINATED BY '\\t' (id, @text) "
                      "SET v = CONCAT('replaced ', LEFT(@text, 20))",
                 first=first),
            Load(name, f"{db}.load_m", 30000, first=first),
            Load(name, f"{db}.load_half", 30000, first=first, fail=1242),
            Load(name, f"{db}.load_none", 30000, first=first, fail=1242),
        ] + [filler]
    return [statement for statement in statements if statement is not None]


def load_data(count: int) -> list:
    return loads(count, "STATEMENT")


def load_data_mixed(count: int) -> list:
    return loads(count, "MIXED")


def incident(count: int) -> list:
    # the statement cache's smallest size; a 100 KB row does not fit
    statements = [
        "CREATE TABLE IF NOT EXISTS qa.lost (id INT AUTO_INCREMENT PRIMARY "
        "KEY, b LONGBLOB) ENGINE=MyISAM;",
        "SET GLOBAL max_binlog_stmt_cache_size = 4096;"]
    for index in range(count):
        statements.append(
            f"BEGIN; INSERT INTO qa.t (payload) VALUES ({BLOB}); COMMIT;")
        if index % 2 == 0:
            statements.append(Expect(
                1705, "INSERT INTO qa.lost (b) VALUES "
                "(REPEAT('lost', 25000));"))
    statements.append("SET GLOBAL max_binlog_stmt_cache_size = DEFAULT;")
    return statements


def gipk(count: int) -> list:
    statements = [
        "SET SESSION sql_generate_invisible_primary_key = ON;",
        "CREATE TABLE IF NOT EXISTS qa.g (a INT, payload LONGBLOB) "
        "ENGINE=InnoDB;",
        "CREATE TABLE IF NOT EXISTS qa.g_minimal (a INT, b VARCHAR(20), "
        "payload LONGBLOB) ENGINE=InnoDB;"]
    for index in range(count):
        statements.append(
            f"BEGIN; INSERT INTO qa.g (a, payload) VALUES ({index}, {BLOB}); "
            f"UPDATE qa.g SET a = a + 100 WHERE a = {index}; COMMIT;")
        statements.append(
            f"SET SESSION binlog_row_image = MINIMAL; BEGIN; "
            f"INSERT INTO qa.g_minimal (a, b, payload) VALUES ({index}, "
            f"'m', {BLOB}); UPDATE qa.g_minimal SET b = 'n' WHERE a = "
            f"{index}; DELETE FROM qa.g WHERE a = {index + 99}; COMMIT;")
    return statements


def stmt_vars(count: int) -> list:
    statements = [
        "CREATE TABLE IF NOT EXISTS qa.sv (id INT AUTO_INCREMENT PRIMARY "
        "KEY, payload LONGBLOB, r DOUBLE, u VARCHAR(40), n DECIMAL(30,10), "
        "m VARCHAR(20) CHARACTER SET latin1) ENGINE=InnoDB;",
        "CREATE TABLE IF NOT EXISTS qa.sv_ref (id INT AUTO_INCREMENT "
        "PRIMARY KEY, ref INT) ENGINE=InnoDB;",
        "SET SESSION binlog_format = 'STATEMENT';"]
    for index in range(count):
        statements.append(
            f"SET @payload = {BLOB}, @u = 'user \u017e\U0001F600 {index}', "
            f"@n = 12345678901234567890.0123456789, @nothing = NULL, "
            f"@m = _latin1'caf\u00e9'; "
            f"BEGIN; INSERT INTO qa.sv (payload, r, u, n, m) VALUES "
            f"(@payload, RAND({index}) + RAND(), @u, @n + {index}, @m); "
            f"INSERT INTO qa.sv_ref (ref) VALUES (LAST_INSERT_ID()); "
            f"UPDATE qa.sv SET u = COALESCE(@nothing, CONCAT(u, '+')) "
            f"WHERE id = LAST_INSERT_ID(); COMMIT;")
    return statements


VARIETIES = {"compression": compression,
             "minimal_row_image": minimal_row_image,
             "partial_json": partial_json,
             "xa": xa,
             "tagged_gtid": tagged_gtid,
             "rows_query": rows_query,
             "row_metadata_full": row_metadata_full,
             "load_data": load_data,
             "load_data_mixed": load_data_mixed,
             "incident": incident,
             "gipk": gipk,
             "stmt_vars": stmt_vars}


def fetch_and_kill(binsrv, source, statements: list, kill_after_bytes: int
                   ) -> "list | None":
    """Starts fetch (logging every event it receives), feeds the workload,
    and SIGKILLs fetch once the storage has grown by 'kill_after_bytes'.
    Returns the event types fetch had received of an event group it had not
    received completely when it was killed (None: the kill fell between
    groups)."""
    start_size = binsrv.stored_data_size()
    write_config = binsrv.write_config

    def write_trace_config():
        write_config()
        config = json.loads(binsrv.config_path.read_text())
        config["logger"]["level"] = "trace"
        binsrv.config_path.write_text(json.dumps(config, indent=2))

    binsrv.write_config = write_trace_config
    try:
        process = binsrv.start_fetch()
    finally:
        binsrv.write_config = write_config
    error = []

    def feed():
        try:
            run_sql(source, statements)
        except Exception as problem:  # reported after the join
            error.append(problem)

    thread = threading.Thread(target=feed)
    thread.start()
    deadline = time.monotonic() + 40
    while (process.poll() is None and time.monotonic() < deadline and
           binsrv.stored_data_size() - start_size < kill_after_bytes):
        time.sleep(0.005)
    if process.poll() is None:
        process.send_signal(signal.SIGKILL)
    process.communicate()
    thread.join()
    if error:
        raise error[0]
    return partial_group(binsrv)


# a trace log entry of an event spans several lines (common header, post
# header, body) up to the next entry's '[<timestamp>]'
PARSED_EVENT = re.compile(r"event  : \[parsed\] (.*?)(?=\n\[|\Z)", re.S)
EVENT_TYPE = re.compile(r"type: (\w+)")
EVENT_SIZE = re.compile(r"event size: (\d+)")
TRANSACTION_LENGTH = re.compile(r"transaction_length: (\d+)")


def partial_group(binsrv) -> "list | None":
    """From fetch's trace log: the events received of the last event group
    if fewer bytes than its GTID event's transaction_length arrived."""
    if not binsrv.log_path.exists():
        return None
    # each fetch starts a new log file
    text = binsrv.log_path.read_bytes().decode(errors="replace")
    group = None
    for match in PARSED_EVENT.finditer(text):
        entry = match.group(1)
        kind = EVENT_TYPE.search(entry)
        size = EVENT_SIZE.search(entry)
        if kind is None or size is None:
            continue
        kind, size = kind.group(1), int(size.group(1))
        length = TRANSACTION_LENGTH.search(entry)
        if length is not None:
            group = {"length": int(length.group(1)), "received": 0,
                     "types": []}
        if group is not None:
            group["received"] += size
            group["types"].append(kind)
    if group is None or group["received"] >= group["length"]:
        return None
    compact = []
    for label in group["types"]:
        if compact and compact[-1][0] == label:
            compact[-1][1] += 1
        else:
            compact.append([label, 1])
    return [label if times == 1 else f"{label}x{times}"
            for label, times in compact] + [
        f"{group['received']}/{group['length']} bytes"]


# event types the source's binlogs must hold for a kind to test anything
# (the setting it relies on took effect)
REQUIRED_EVENTS = {
    "compression": ["TRANSACTION_PAYLOAD"],
    "partial_json": ["PARTIAL_UPDATE"],
    "xa": ["XA_PREPARE"],
    "tagged_gtid": ["GTID_TAGGED"],
    "rows_query": ["ROWS_QUERY"],
    "load_data": ["BEGIN_LOAD_QUERY", "APPEND_BLOCK", "EXECUTE_LOAD_QUERY",
                  "DELETE_FILE"],
    "incident": ["INCIDENT"],
    "stmt_vars": ["USER_VAR", "INTVAR", "RAND"],
}


def source_event_counts(source) -> dict:
    """How many events of each type the source's binlogs hold."""
    counts = {}
    for binlog in source.binlog_names():
        for _, type_code, _ in harness.parse_events(
                source.binlog_path(binlog).read_bytes()):
            label = EVENT_NAMES.get(type_code, str(type_code))
            counts[label] = counts.get(label, 0) + 1
    return counts


def run_variety(args, name: str, generator) -> dict:
    gtid = args.mode == "gtid"
    source = harness.MySQLServer(args.mysql_basedir, args.workdir / name,
                                 args.port, gtid, server_id=1)
    harness.SERVER = source
    harness.BINSRV = binsrv = harness.BinlogServer(
        args.binsrv, args.workdir / (name + "-binsrv"), args.port, gtid)
    result = {"variety": name, "mode": args.mode}
    source.start()
    try:
        if name == "tagged_gtid" and source.version() < (8, 4, 0):
            result["skipped"] = "tagged GTIDs need MySQL 8.4+"
            result["ok"] = True
            return result
        if name == "tagged_gtid" and not gtid:
            result["skipped"] = "tagged GTIDs need GTID mode"
            result["ok"] = True
            return result

        machine = harness.FetchCrashMachine()
        machine.start_from_scratch()
        machine.steps = []

        # 1. a full fetch of this event type must be byte-identical
        try:
            run_sql(source, generator(12))
        except RuntimeError as problem:
            result["workload_error"] = str(problem)[:300]
            result["ok"] = False
            return result
        binsrv.checkpoint_size = "4K"
        try:
            machine.fetch_to_the_end()
            result["exact_copy"] = True
        except harness.Failure as failure:
            result["exact_copy"] = False
            result["copy_error"] = str(failure)[:400]

        # 2. kill mid-stream and resume, several times: tests boundary
        # detection for the type; 'kill_tails' shows where each kill landed
        result["prefix_after_kill"] = True
        result["kill_tails"] = []
        for kill_after_bytes in KILL_AFTER_BYTES:
            try:
                result["kill_tails"].append(fetch_and_kill(
                    binsrv, source, generator(10),
                    kill_after_bytes=kill_after_bytes))
                machine.storage_holds_prefixes()
            except harness.Failure as failure:
                result["prefix_after_kill"] = False
                result.setdefault("prefix_error", str(failure)[:400])
            try:
                machine.fetch_to_the_end()
                result["exact_copy_after_resume"] = \
                    result.get("exact_copy_after_resume", True)
            except harness.Failure as failure:
                result["exact_copy_after_resume"] = False
                result.setdefault("resume_error", str(failure)[:400])
        result["kill_inside_group"] = any(
            tail is not None for tail in result["kill_tails"])

        counts = source_event_counts(source)
        result["source_events"] = {
            label: counts[label] for label in sorted(counts)
            if label not in ("FORMAT_DESCRIPTION", "PREVIOUS_GTIDS", "ROTATE",
                             "GTID", "ANONYMOUS_GTID", "QUERY", "XID",
                             "TABLE_MAP", "WRITE_ROWS", "UPDATE_ROWS",
                             "DELETE_ROWS")}
        missing = [label for label in REQUIRED_EVENTS.get(name, [])
                   if not counts.get(label)]
        if name == "load_data_mixed" and counts.get("EXECUTE_LOAD_QUERY"):
            missing.append("no EXECUTE_LOAD_QUERY in MIXED format")
        if missing:
            result["missing_events"] = missing
        result["binlogs"] = len(binsrv.indexed_binlogs())
    finally:
        source.stop()
    result["ok"] = bool(result.get("exact_copy") and
                        result.get("prefix_after_kill") and
                        result.get("exact_copy_after_resume") and
                        not result.get("missing_events"))
    return result


def main():
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    parser.add_argument("--mysql-basedir", type=Path, required=True)
    parser.add_argument("--binsrv", type=Path, required=True)
    parser.add_argument("--workdir", type=Path, required=True)
    parser.add_argument("--port", type=int, default=23464)
    parser.add_argument("--mode", choices=["gtid", "position"],
                        default="gtid")
    parser.add_argument("--varieties", default=",".join(VARIETIES))
    args = parser.parse_args()
    args.mysql_basedir = args.mysql_basedir.expanduser()
    args.binsrv = args.binsrv.expanduser()
    args.workdir = args.workdir.expanduser().resolve()
    args.workdir.mkdir(parents=True, exist_ok=True)
    global WORKDIR
    WORKDIR = args.workdir

    ok = True
    for name in args.varieties.split(","):
        try:
            result = run_variety(args, name, VARIETIES[name])
        except Exception as error:  # a variety crashing is itself a result
            result = {"variety": name, "ok": False,
                      "exception": f"{type(error).__name__}: {error}"[:400]}
        print(json.dumps(result), flush=True)
        ok = ok and result.get("ok", False)
    return 0 if ok else 1


if __name__ == "__main__":
    sys.exit(main())
