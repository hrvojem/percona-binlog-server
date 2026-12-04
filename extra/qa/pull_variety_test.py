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

"""A MySQL replica of 'binlog_server pull' ends with the source's data.

event_variety_test.py checks that 'fetch' stores less common events byte
for byte; the other pull harnesses replicate plain inserts. Here a source
writes a broad workload, one database per kind, while 'pull' streams it
and a MySQL replica applies it from 'pull'. Kinds:

  types        every column type (integers at their limits, DECIMAL(65,30),
               FLOAT / DOUBLE, BIT(64), temporal types with microseconds,
               utf8mb4 text with 4-byte characters, binary strings, a 1 MB
               blob, ENUM / SET, JSON, GEOMETRY, virtual and stored
               generated columns), NULLs, then UPDATE and DELETE;
  row_images   binlog_row_image MINIMAL and NOBLOB, on a table with a
               primary key and on one without any key (duplicate rows,
               UPDATE / DELETE ... LIMIT);
  partial_json binlog_row_value_options=PARTIAL_JSON: JSON_SET,
               JSON_REPLACE and JSON_REMOVE on large documents;
  compression  binlog_transaction_compression=ON, large transactions;
  statement    binlog_format STATEMENT and MIXED (MIXED logs UUID() as
               rows);
  ddl          CREATE / ALTER (column, index) / RENAME / TRUNCATE / DROP
               TABLE, CREATE TABLE ... SELECT, a view, a function, a
               procedure and a trigger, all used;
  xa           XA transactions: committed, rolled back after PREPARE, and
               COMMIT ONE PHASE;
  large        a transaction of 20000 rows and an 8 MB row (below the 16 MB
               event limit of ticket 10, PBS-76);
  savepoints   SAVEPOINT / ROLLBACK TO, a rolled-back transaction, and a
               non-transactional MyISAM table;
  charsets     latin1, utf8mb4 and binary columns with their collations;
  tagged       (GTID mode, 8.3+) tagged GTIDs ('AUTOMATIC:<tag>');
  empty        (GTID mode) empty transactions given GTIDs of another UUID;
  vector       (9.0+) VECTOR columns: float limits, the smallest normal
               float, negative zero, NULLs, a 16383-dimension (64 KB)
               value, UPDATE and DELETE;
  vector_index (Percona Server 9.7) HNSW vector indexes, Euclidean and
               cosine: rows written, changed and deleted, a rolled-back
               insert, the first index added in place to a table with
               rows, OPTIMIZE, drop and re-add in one ALTER, a copying
               rebuild, one beside a FULLTEXT index, the last index
               dropped, renames within and across schemas, TRUNCATE.
               The graph lives in hidden tables that are never binlogged,
               so a replica builds its own: beyond the table comparison,
               CHECK TABLE must pass and the index must find a few stored
               vectors themselves (approximate results beyond an exact
               match may differ between servers).

The storage is a file storage by default; --encrypted encrypts it (KEK
'alpha' of the repository's sample keyring, AES-256-CTR) and --storage s3 puts it
on an S3-compatible server (--s3-bucket-dir), so the replicas are served
through those read paths. --rewrite (GTID mode) stores the binlogs in
rewrite mode, under names and sizes of the Binlog Server's own
('rewritten.NNNNNN', 32 KB), and the 'replay' replica then starts by binlog
name and position ('rewritten.000001', 4) instead of auto-positioning, so
it follows the ROTATE events and positions that rewrite mode generates.

Two phases: 'live' (the replica is connected while the workload runs) and
'replay' (a reset replica replicates everything again from the storage).
After each the replica's databases, tables (SHOW CREATE TABLE, row count
and CHECKSUM TABLE), views, routines and triggers must equal the source's,
its threads must report no error and, in GTID mode, its GTID_EXECUTED must
equal the source's. A kind whose statements this MySQL version refuses is
reported as skipped. One JSON line per phase, then one per kind with the
kind's own differences: a difference fails its kind's line, and the
phase's line (catch-up, thread errors, extra databases, GTID_EXECUTED)
only lists the kinds that differ, so one difference is not counted twice.

Uses the helpers of fetch_crash_test.py and pull_replica_test.py. Example:

  PYTHONPATH=~/ws/qa/pylib python3 pull_variety_test.py \\
    --mysql-basedir ~/ws/dist/mysql-8.4.8-linux-glibc2.28-x86_64-minimal \\
    --binsrv ~/ws/percona-binlog-server-build-debug_gcc14/binlog_server \\
    --workdir ~/ws/qa/pull-variety --mode gtid
"""

import argparse
import json
import os
import re
import shutil
import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

import event_variety_test as variety  # noqa: E402
import fetch_crash_test as harness  # noqa: E402
import pull_replica_test as replication  # noqa: E402

CATCH_UP_SECONDS = 300
OTHER_UUID = "22222222-3333-4444-8555-666666666666"
TAG = "qa"
# errors that mean this MySQL version lacks a feature (unknown system
# variable, not supported yet, a syntax it does not know): the kind is
# skipped; any other error fails it
UNSUPPORTED = re.compile(r"ERROR (1193|1235|1064) ")
PREFIX = "qv_"
# the 'alpha' record of the repository's sample keyring: its record 'beta'
# holds 31 bytes for AES-256-GCM, so every build rejects the whole file
# (ticket 52, PBS-160)
KEYRING_SOURCE = Path(__file__).resolve().parents[2] / "keyring_data.json"
KEYRING: Path = None  # written into the work directory by main()
ENCRYPTION = {"format": "generic", "kek_id": "alpha", "cipher": "AES-256-CTR"}
REWRITE = {"base_file_name": "rewritten", "file_size": "32K"}


def types() -> list:
    columns = (
        "id INT NOT NULL AUTO_INCREMENT PRIMARY KEY, "
        "c_tiny TINYINT, c_utiny TINYINT UNSIGNED, c_small SMALLINT, "
        "c_med MEDIUMINT, c_int INT, c_big BIGINT, c_ubig BIGINT UNSIGNED, "
        "c_dec DECIMAL(65,30), c_float FLOAT, c_double DOUBLE, c_bit BIT(64), "
        "c_date DATE, c_time TIME(6), c_dt DATETIME(6), "
        "c_ts TIMESTAMP(6) NULL, c_year YEAR, c_char CHAR(20), "
        "c_varchar VARCHAR(2000), c_bin BINARY(16), c_varbin VARBINARY(300), "
        "c_text MEDIUMTEXT, c_blob LONGBLOB, c_enum ENUM('a','b','c'), "
        "c_set SET('x','y','z'), c_json JSON, c_geo GEOMETRY, "
        "c_gen_v BIGINT AS (c_int * 2) VIRTUAL, "
        "c_gen_s VARCHAR(40) AS (CONCAT(c_char, '!')) STORED")
    names = ("c_tiny, c_utiny, c_small, c_med, c_int, c_big, c_ubig, c_dec, "
             "c_float, c_double, c_bit, c_date, c_time, c_dt, c_ts, c_year, "
             "c_char, c_varchar, c_bin, c_varbin, c_text, c_blob, c_enum, "
             "c_set, c_json, c_geo")
    rows = [
        # the lower limits
        "-128, 0, -32768, -8388608, -2147483648, -9223372036854775808, 0, "
        "-99999999999999999999999999999999999.999999999999999999999999999999,"
        " -3.40282e38, -1.7976931348623157e308, b'0', '1000-01-01', "
        "'-838:59:59.000000', '1000-01-01 00:00:00.000000', "
        "'1970-01-01 00:00:01.000000', 1901, '', '', "
        "UNHEX('00000000000000000000000000000000'), '', '', '', 'a', '', "
        "'[]', ST_GeomFromText('POINT(0 0)')",
        # the upper limits
        "127, 255, 32767, 8388607, 2147483647, 9223372036854775807, "
        "18446744073709551615, "
        "99999999999999999999999999999999999.999999999999999999999999999999, "
        "3.40282e38, 1.7976931348623157e308, b'1111111111111111111111111111"
        "111111111111111111111111111111111111', '9999-12-31', "
        "'838:59:59.000000', '9999-12-31 23:59:59.999999', "
        "'2038-01-19 03:14:07.999999', 2155, REPEAT('z', 20), "
        "REPEAT('é', 2000), UNHEX(REPEAT('FF', 16)), "
        "UNHEX(REPEAT('00FF', 150)), REPEAT('\U0001F600', 5000), "
        "REPEAT(UNHEX('00010203FEFF'), 175000), 'c', 'x,y,z', "
        "'{\"a\": [1, 2, {\"b\": null}], \"c\": \"\U0001F600\"}', "
        "ST_GeomFromText('POLYGON((0 0, 10 0, 10 10, 0 10, 0 0))')",
        # NULLs everywhere
        ", ".join(["NULL"] * 26),
        # ordinary values
        "1, 2, 3, 4, 5, 6, 7, 1.5, 0.25, 1e-300, b'101', '2026-11-04', "
        "'12:34:56.789012', '2026-11-04 12:34:56.123456', "
        "'2026-11-04 12:34:56.654321', 2026, 'chars', "
        "'žšćčđ 中文 \U0001F680', "
        "UNHEX('0102030405060708090A0B0C0D0E0F10'), UNHEX('DEADBEEF'), "
        "'text', UNHEX('CAFEBABE'), 'b', 'x,z', "
        "'{\"k\": 1.25e10, \"s\": \"x\"}', "
        "ST_GeomFromText('LINESTRING(0 0, 1 1, 2 0)')",
    ]
    statements = [f"CREATE DATABASE {PREFIX}types;",
                  f"CREATE TABLE {PREFIX}types.t ({columns}) ENGINE=InnoDB;"]
    for row in rows:
        statements.append(
            f"INSERT INTO {PREFIX}types.t ({names}) VALUES ({row});")
    statements += [
        f"UPDATE {PREFIX}types.t SET c_int = c_int DIV 2, c_char = 'upd', "
        f"c_json = JSON_SET(COALESCE(c_json, '{{}}'), '$.u', 1) "
        f"WHERE id IN (1, 4);",
        f"UPDATE {PREFIX}types.t SET c_blob = NULL, c_text = 'short' "
        f"WHERE id = 2;",
        f"DELETE FROM {PREFIX}types.t WHERE id = 3;",
    ]
    return statements


def row_images() -> list:
    db = PREFIX + "row_images"
    statements = [
        f"CREATE DATABASE {db};",
        f"CREATE TABLE {db}.pk (id INT PRIMARY KEY, a INT, b LONGBLOB, "
        f"c VARCHAR(100)) ENGINE=InnoDB;",
        f"CREATE TABLE {db}.nokey (a INT, b VARCHAR(100), c LONGBLOB) "
        f"ENGINE=InnoDB;",
    ]
    for image in ("MINIMAL", "NOBLOB", "FULL"):
        base = {"MINIMAL": 0, "NOBLOB": 100, "FULL": 200}[image]
        statements.append(f"SET SESSION binlog_row_image = {image};")
        for index in range(base, base + 20):
            statements.append(
                f"INSERT INTO {db}.pk VALUES ({index}, {index}, "
                f"REPEAT('b', {index * 100}), 'c{index}');")
            # duplicate rows in the keyless table
            statements.append(
                f"INSERT INTO {db}.nokey VALUES ({index % 5}, 'dup', "
                f"REPEAT('x', {index}));")
        statements += [
            f"UPDATE {db}.pk SET a = a + 1000 WHERE id BETWEEN {base} AND "
            f"{base + 9};",
            f"UPDATE {db}.pk SET b = REPEAT('n', 50) WHERE id = {base + 3};",
            f"DELETE FROM {db}.pk WHERE id = {base + 5};",
            f"UPDATE {db}.nokey SET b = 'changed' WHERE a = 1 LIMIT 2;",
            f"DELETE FROM {db}.nokey WHERE a = 2 LIMIT 1;",
        ]
    statements.append("SET SESSION binlog_row_image = FULL;")
    return statements


def partial_json() -> list:
    db = PREFIX + "partial_json"
    document = ("JSON_OBJECT('id', {i}, 'name', REPEAT('n', 2000), "
                "'list', JSON_ARRAY(1, 2, 3, REPEAT('l', 500)), "
                "'nested', JSON_OBJECT('a', JSON_OBJECT('b', {i})))")
    statements = [
        f"CREATE DATABASE {db};",
        f"CREATE TABLE {db}.j (id INT PRIMARY KEY, doc JSON) ENGINE=InnoDB;",
        "SET SESSION binlog_row_value_options = PARTIAL_JSON;",
    ]
    for index in range(30):
        statements.append(f"INSERT INTO {db}.j VALUES ({index}, "
                          f"{document.format(i=index)});")
    statements += [
        f"UPDATE {db}.j SET doc = JSON_SET(doc, '$.nested.a.b', 'set', "
        f"'$.new', 7) WHERE id < 10;",
        f"UPDATE {db}.j SET doc = JSON_REPLACE(doc, '$.name', 'short') "
        f"WHERE id BETWEEN 10 AND 19;",
        f"UPDATE {db}.j SET doc = JSON_REMOVE(doc, '$.list[1]') "
        f"WHERE id >= 20;",
        f"UPDATE {db}.j SET doc = JSON_SET(doc, '$.list[0]', 100), "
        f"doc = JSON_REMOVE(doc, '$.nested') WHERE id % 7 = 0;",
        "SET SESSION binlog_row_value_options = '';",
    ]
    return statements


def compression() -> list:
    db = PREFIX + "compression"
    statements = [
        f"CREATE DATABASE {db};",
        f"CREATE TABLE {db}.c (id INT AUTO_INCREMENT PRIMARY KEY, "
        f"v VARCHAR(200), b MEDIUMBLOB) ENGINE=InnoDB;",
        "SET SESSION binlog_transaction_compression = ON;",
    ]
    for batch in range(10):
        values = ", ".join(f"('v{batch}-{index}', REPEAT('compress', 200))"
                           for index in range(100))
        statements.append(f"BEGIN; INSERT INTO {db}.c (v, b) VALUES "
                          f"{values}; UPDATE {db}.c SET v = CONCAT(v, '+') "
                          f"WHERE id % 3 = {batch % 3}; COMMIT;")
    statements += [f"DELETE FROM {db}.c WHERE id % 10 = 0;",
                   "SET SESSION binlog_transaction_compression = OFF;"]
    return statements


def statement() -> list:
    db = PREFIX + "statement"
    return [
        f"CREATE DATABASE {db};",
        f"CREATE TABLE {db}.s (id INT PRIMARY KEY, v VARCHAR(100), "
        f"u VARCHAR(36)) ENGINE=InnoDB;",
        "SET SESSION binlog_format = 'STATEMENT';",
        f"INSERT INTO {db}.s VALUES (1, 'stmt', NULL), (2, 'stmt', NULL);",
        f"UPDATE {db}.s SET v = CONCAT(v, '-updated') WHERE id = 1;",
        "SET SESSION binlog_format = 'MIXED';",
        # UUID() is unsafe for statement logging: MIXED logs it as rows
        f"INSERT INTO {db}.s VALUES (3, 'mixed', UUID());",
        f"INSERT INTO {db}.s SELECT id + 10, v, NULL FROM {db}.s "
        f"WHERE id < 3;",
        f"DELETE FROM {db}.s WHERE id = 2;",
        "SET SESSION binlog_format = 'ROW';",
    ]


def ddl() -> list:
    db = PREFIX + "ddl"
    return [
        f"CREATE DATABASE {db};",
        f"CREATE TABLE {db}.a (id INT PRIMARY KEY, v INT) ENGINE=InnoDB;",
        f"INSERT INTO {db}.a VALUES (1, 10), (2, 20), (3, 30);",
        f"ALTER TABLE {db}.a ADD COLUMN w VARCHAR(20) DEFAULT 'w', "
        f"ADD INDEX v_index (v);",
        f"INSERT INTO {db}.a VALUES (4, 40, 'four');",
        f"ALTER TABLE {db}.a MODIFY COLUMN v BIGINT, DROP INDEX v_index;",
        f"RENAME TABLE {db}.a TO {db}.b;",
        f"CREATE TABLE {db}.c (id INT PRIMARY KEY, v BIGINT) "
        f"SELECT id, v FROM {db}.b;",
        f"CREATE TABLE {db}.gone (id INT PRIMARY KEY) ENGINE=InnoDB;",
        f"INSERT INTO {db}.gone VALUES (1);",
        f"DROP TABLE {db}.gone;",
        f"CREATE TABLE {db}.emptied (id INT PRIMARY KEY) ENGINE=InnoDB;",
        f"INSERT INTO {db}.emptied VALUES (1), (2);",
        f"TRUNCATE TABLE {db}.emptied;",
        f"CREATE VIEW {db}.view_b AS SELECT id, v * 2 AS v2 FROM {db}.b;",
        f"CREATE FUNCTION {db}.twice(x BIGINT) RETURNS BIGINT DETERMINISTIC "
        f"RETURN x * 2;",
        f"CREATE TABLE {db}.audit (id INT AUTO_INCREMENT PRIMARY KEY, "
        f"note VARCHAR(100)) ENGINE=InnoDB;",
        f"CREATE TRIGGER {db}.b_insert AFTER INSERT ON {db}.b FOR EACH ROW "
        f"INSERT INTO {db}.audit (note) VALUES (CONCAT('inserted ', "
        f"NEW.id));",
        f"CREATE PROCEDURE {db}.add_row(new_id INT) INSERT INTO {db}.b "
        f"(id, v) VALUES (new_id, {db}.twice(new_id));",
        f"CALL {db}.add_row(5);",
        f"CALL {db}.add_row(6);",
        f"INSERT INTO {db}.b (id, v) VALUES (7, {db}.twice(7));",
    ]


def xa() -> list:
    db = PREFIX + "xa"
    return [
        f"CREATE DATABASE {db};",
        f"CREATE TABLE {db}.x (id INT PRIMARY KEY, v VARCHAR(20)) "
        f"ENGINE=InnoDB;",
        f"XA START 'qa1'; INSERT INTO {db}.x VALUES (1, 'committed'); "
        f"XA END 'qa1'; XA PREPARE 'qa1'; XA COMMIT 'qa1';",
        f"XA START 'qa2'; INSERT INTO {db}.x VALUES (2, 'rolled back'); "
        f"XA END 'qa2'; XA PREPARE 'qa2'; XA ROLLBACK 'qa2';",
        f"XA START 'qa3'; INSERT INTO {db}.x VALUES (3, 'one phase'); "
        f"XA END 'qa3'; XA COMMIT 'qa3' ONE PHASE;",
        f"XA START 'qa4'; UPDATE {db}.x SET v = 'updated' WHERE id = 1; "
        f"DELETE FROM {db}.x WHERE id = 3; XA END 'qa4'; XA PREPARE 'qa4'; "
        f"XA COMMIT 'qa4';",
    ]


def large() -> list:
    db = PREFIX + "large"
    statements = [
        f"CREATE DATABASE {db};",
        f"CREATE TABLE {db}.many (id INT PRIMARY KEY, v VARCHAR(64)) "
        f"ENGINE=InnoDB;",
        f"CREATE TABLE {db}.big (id INT PRIMARY KEY, b LONGBLOB) "
        f"ENGINE=InnoDB;",
    ]
    # the rows are generated by the server (a command line holds about
    # 128 KB); MySQL 9.7 resolves the CTE name in INSERT ... WITH against
    # the default database, and its minimal build has no MD5()
    rows = ("WITH RECURSIVE seq (n) AS (SELECT {first} UNION ALL SELECT "
            "n + 1 FROM seq WHERE n < {last}) SELECT n, CONCAT('row-', n) "
            "FROM seq")
    statements.append(
        f"USE {db}; SET SESSION cte_max_recursion_depth = 20000; BEGIN; "
        f"INSERT INTO {db}.many {rows.format(first=0, last=9999)}; "
        f"INSERT INTO {db}.many {rows.format(first=10000, last=19999)}; "
        "COMMIT;")
    # 8 MB: one event well past the 64 KB binlog size, below 16 MB
    statements.append(f"INSERT INTO {db}.big VALUES (1, "
                      f"REPEAT(UNHEX('0123456789ABCDEF'), 1048576));")
    statements.append(f"UPDATE {db}.many SET v = 'updated' "
                      f"WHERE id % 1000 = 0;")
    return statements


def savepoints() -> list:
    db = PREFIX + "savepoints"
    return [
        f"CREATE DATABASE {db};",
        f"CREATE TABLE {db}.s (id INT PRIMARY KEY, v VARCHAR(20)) "
        f"ENGINE=InnoDB;",
        f"CREATE TABLE {db}.m (id INT PRIMARY KEY, v VARCHAR(20)) "
        f"ENGINE=MyISAM;",
        f"BEGIN; INSERT INTO {db}.s VALUES (1, 'kept'); SAVEPOINT one; "
        f"INSERT INTO {db}.s VALUES (2, 'undone'); ROLLBACK TO SAVEPOINT "
        f"one; INSERT INTO {db}.s VALUES (3, 'kept'); COMMIT;",
        f"BEGIN; INSERT INTO {db}.s VALUES (4, 'never'); ROLLBACK;",
        f"INSERT INTO {db}.m VALUES (1, 'myisam'), (2, 'myisam');",
        f"UPDATE {db}.m SET v = 'myisam-upd' WHERE id = 1;",
        f"DELETE FROM {db}.m WHERE id = 2;",
    ]


def charsets() -> list:
    db = PREFIX + "charsets"
    return [
        f"CREATE DATABASE {db} CHARACTER SET latin1;",
        f"CREATE TABLE {db}.c (id INT PRIMARY KEY, "
        f"l VARCHAR(50) CHARACTER SET latin1 COLLATE latin1_swedish_ci, "
        f"u VARCHAR(50) CHARACTER SET utf8mb4 COLLATE utf8mb4_0900_as_cs, "
        f"g VARCHAR(50) CHARACTER SET gbk, "
        f"b VARBINARY(50)) ENGINE=InnoDB;",
        f"INSERT INTO {db}.c VALUES (1, 'café åäö', "
        f"'\U0001F44D жить', '中文', "
        f"UNHEX('C3A9'));",
        f"INSERT INTO {db}.c VALUES (2, 'A', 'a', 'x', UNHEX('00'));",
        f"UPDATE {db}.c SET u = CONCAT(u, '\U0001F600') WHERE id = 1;",
    ]


def tagged() -> list:
    db = PREFIX + "tagged"
    return [
        f"CREATE DATABASE {db};",
        f"CREATE TABLE {db}.t (id INT PRIMARY KEY) ENGINE=InnoDB;",
        f"SET gtid_next = 'AUTOMATIC:{TAG}'; "
        f"INSERT INTO {db}.t VALUES (1); INSERT INTO {db}.t VALUES (2); "
        f"SET gtid_next = 'AUTOMATIC';",
        f"INSERT INTO {db}.t VALUES (3);",
    ]


def empty() -> list:
    return [f"SET gtid_next = '{OTHER_UUID}:{gno}'; BEGIN; COMMIT; "
            f"SET gtid_next = 'AUTOMATIC';" for gno in range(1, 6)]


def rows_query() -> list:
    db = PREFIX + "rows_query"
    statements = [
        f"CREATE DATABASE {db};",
        f"CREATE TABLE {db}.r (id INT AUTO_INCREMENT PRIMARY KEY, "
        f"t LONGTEXT CHARACTER SET utf8mb4, n INT) ENGINE=InnoDB;",
        "SET SESSION binlog_rows_query_log_events = ON;",
    ]
    # around the one-byte length of the ROWS_QUERY event, and far beyond
    for index, size in enumerate((0, 150, 170, 171, 172, 173, 250, 4000,
                                  60_000)):
        statements.append(
            f"INSERT INTO {db}.r (t, n) VALUES "
            f"('{variety.multibyte(size)}', {index});")
    statements += [
        f"BEGIN; UPDATE {db}.r SET t = CONCAT(t, '\u017e') WHERE n < 4; "
        f"DELETE FROM {db}.r WHERE n = 5; INSERT INTO {db}.r (t, n) VALUES "
        f"('{variety.multibyte(30_000)}', 100); COMMIT;",
    ]
    return statements


def row_metadata() -> list:
    db = PREFIX + "row_metadata"
    statements = [
        "SET GLOBAL binlog_row_metadata = FULL;",
        f"CREATE DATABASE {db};",
        f"CREATE TABLE {db}.meta (a INT UNSIGNED NOT NULL, "
        f"b VARCHAR(40) CHARACTER SET latin1 NOT NULL, "
        f"c TINYINT, d ENUM('one','two','\u017eiv') DEFAULT 'one', "
        f"e SET('r','g','\U0001F600'), "
        f"f VARCHAR(100) CHARACTER SET utf8mb4 COLLATE utf8mb4_0900_as_cs, "
        f"g CHAR(10) CHARACTER SET gbk, h GEOMETRY NOT NULL SRID 4326, "
        f"i INT INVISIBLE DEFAULT 7, j JSON, k BIT(12), "
        f"m MEDIUMINT UNSIGNED, n DECIMAL(30,10) UNSIGNED, "
        f"l BIGINT UNSIGNED INVISIBLE, "
        f"PRIMARY KEY (b, a)) ENGINE=InnoDB;",
        variety.wide_table_sql(f"{db}.wide"),
    ]
    wide = "nnnnnnnnnnnnnnnnnnnnnnnnnnnnnnnnnnnnnnnnnnnnnnnnnnnnnnnn"
    for index in range(20):
        statements.append(
            f"INSERT INTO {db}.meta (a, b, c, d, e, f, g, h, i, j, k, m, n, "
            f"l) VALUES ({index}, 'k{index}', -{index}, '\u017eiv', "
            f"'r,\U0001F600', 'F\u00e9{index}', '\u4e2d', "
            f"ST_SRID(POINT(45, {index}), 4326), {index}, "
            f"JSON_OBJECT('i', {index}), b'101', 16777215, "
            f"12345678901234567890.0123456789, 18446744073709551615);")
        statements.append(
            f"INSERT INTO {db}.wide (c000_{wide}, c003_{wide}, c005_{wide}, "
            f"c006_{wide}, c007_{wide}, c008_{wide}) VALUES ({index}, "
            f"'caf\u00e9', '\u017eeta', 'x,\u4e2d', "
            f"'2026-12-03 10:00:00.123456', REPEAT('w', {index * 100}));")
    statements += [
        f"UPDATE {db}.meta SET i = i + 1, e = 'g', d = 'two' "
        f"WHERE a % 2 = 0;",
        f"UPDATE {db}.wide SET c001_{wide} = -id, c004_{wide} = "
        f"'\U0001F600' WHERE id % 3 = 0;",
        f"DELETE FROM {db}.meta WHERE a % 5 = 0;",
        f"ALTER TABLE {db}.meta ALTER COLUMN i SET VISIBLE, "
        f"ADD COLUMN o VARCHAR(5) INVISIBLE DEFAULT 'oo';",
        f"INSERT INTO {db}.meta (a, b, h, o) VALUES (100, 'after', "
        f"ST_SRID(POINT(1, 1), 4326), 'new');",
        "SET GLOBAL binlog_row_metadata = MINIMAL;",
    ]
    return statements


def load_data() -> list:
    db = PREFIX + "load_data"
    statements = [f"CREATE DATABASE {db};"]
    statements += variety.loads(0, "STATEMENT", db, rounds=2)
    # the same tables, loaded again in MIXED format (as rows)
    mixed = [statement for statement in
             variety.loads(0, "MIXED", db, rounds=1)
             if not isinstance(statement, str) or
             statement.startswith("SET SESSION")]
    for statement in mixed:
        if isinstance(statement, variety.Load):
            statement.first = 60001
            statement.name = "60001"
    return statements + mixed + ["SET SESSION binlog_format = 'ROW';"]


def gipk() -> list:
    db = PREFIX + "gipk"
    return [
        f"CREATE DATABASE {db};",
        "SET SESSION sql_generate_invisible_primary_key = ON;",
        f"CREATE TABLE {db}.g (a INT, b VARCHAR(50), c LONGBLOB) "
        f"ENGINE=InnoDB;",
        f"CREATE TABLE {db}.dup (a INT, b VARCHAR(20)) ENGINE=InnoDB;",
        f"INSERT INTO {db}.g (a, b, c) VALUES (1, 'one', REPEAT('c', 1000)),"
        f" (2, 'two', NULL), (2, 'two', NULL), (3, 'three', 'x');",
        # identical rows: only the invisible key tells them apart
        f"INSERT INTO {db}.dup VALUES (1, 'same'), (1, 'same'), (1, 'same');",
        f"UPDATE {db}.dup SET b = 'changed' WHERE a = 1 LIMIT 1;",
        f"DELETE FROM {db}.dup WHERE b = 'same' LIMIT 1;",
        "SET SESSION binlog_row_image = MINIMAL;",
        f"UPDATE {db}.g SET b = 'minimal' WHERE a = 2;",
        f"DELETE FROM {db}.g WHERE a = 3;",
        "SET SESSION binlog_row_image = FULL;",
        f"CREATE TABLE {db}.copy SELECT a, b FROM {db}.g;",
        f"ALTER TABLE {db}.g ADD COLUMN d INT DEFAULT 4;",
        f"INSERT INTO {db}.g (a, b) VALUES (10, 'after alter');",
        f"CREATE TABLE {db}.shown (a INT) ENGINE=InnoDB;",
        f"INSERT INTO {db}.shown VALUES (1), (2);",
        f"ALTER TABLE {db}.shown ALTER COLUMN my_row_id SET VISIBLE;",
        f"INSERT INTO {db}.shown (a) VALUES (3);",
        "SET SESSION binlog_format = 'STATEMENT';",
        f"INSERT INTO {db}.g (a, b) VALUES (20, 'statement'), "
        f"(21, 'statement');",
        "SET SESSION binlog_format = 'ROW';",
    ]


def stmt_vars() -> list:
    db = PREFIX + "stmt_vars"
    variables = ("SET @u = 'user \u017e\U0001F600', @l = _latin1'caf\u00e9'"
                 ", @n = 12345678901234567890.0123456789, @nothing = NULL, "
                 "@i = -42; ")
    return [
        f"CREATE DATABASE {db};",
        f"CREATE TABLE {db}.v (id INT AUTO_INCREMENT PRIMARY KEY, "
        f"u VARCHAR(40), l VARCHAR(20) CHARACTER SET latin1, "
        f"n DECIMAL(30,10), z VARCHAR(10), i INT, r DOUBLE) ENGINE=InnoDB;",
        f"CREATE TABLE {db}.ref (id INT AUTO_INCREMENT PRIMARY KEY, "
        f"ref INT, note VARCHAR(40)) ENGINE=InnoDB;",
        f"CREATE TRIGGER {db}.v_after AFTER INSERT ON {db}.v FOR EACH ROW "
        f"INSERT INTO {db}.ref (ref, note) VALUES (NEW.id, @u);",
        f"CREATE PROCEDURE {db}.add_v(x INT) INSERT INTO {db}.v (u, i, r) "
        f"VALUES (@u, x, RAND(x));",
        "SET SESSION binlog_format = 'STATEMENT';",
        variables + f"INSERT INTO {db}.v (u, l, n, z, i, r) VALUES "
        f"(@u, @l, @n, @nothing, @i, RAND(7));",
        variables + f"BEGIN; INSERT INTO {db}.v (u, r) VALUES (@u, RAND()); "
        f"INSERT INTO {db}.ref (ref, note) VALUES (LAST_INSERT_ID(), @l); "
        f"UPDATE {db}.v SET z = COALESCE(@nothing, 'null') "
        f"WHERE id = LAST_INSERT_ID(); COMMIT;",
        variables + f"SET INSERT_ID = 1000; INSERT INTO {db}.v (u) "
        f"VALUES (CONCAT(@u, '!'));",
        variables + f"CALL {db}.add_v(5);",
        variables + f"INSERT INTO {db}.v (u, n, r) SELECT u, @n + id, "
        f"RAND(id) FROM {db}.v WHERE id < 3 ORDER BY id;",
        "SET SESSION binlog_format = 'ROW';",
    ]


# rows numbered first..last generated by the server, 'columns' an SQL
# expression list over n (see large())
def generated(first: int, last: int, columns: str) -> str:
    return (f"WITH RECURSIVE seq (n) AS (SELECT {first} UNION ALL SELECT "
            f"n + 1 FROM seq WHERE n < {last}) SELECT {columns} FROM seq")


def vector() -> list:
    db = PREFIX + "vector"
    # 4 bytes per dimension: 16383 dimensions, the most a VECTOR holds,
    # make a 64 KB value
    def repeated(value: str, dimensions: int) -> str:
        return (f"STRING_TO_VECTOR(CONCAT('[', REPEAT('{value},', "
                f"{dimensions - 1}), '{value}]'))")
    return [
        f"CREATE DATABASE {db};",
        f"CREATE TABLE {db}.t (id INT PRIMARY KEY, v VECTOR(4), "
        f"one VECTOR(1), wide VECTOR(16383)) ENGINE=InnoDB;",
        # float limits, the smallest normal float (STRING_TO_VECTOR refuses
        # denormals), negative zero, NULLs
        f"INSERT INTO {db}.t VALUES (1, STRING_TO_VECTOR("
        f"'[3.4028235e38, -3.4028235e38, 1.17549435e-38, -0]'), "
        f"STRING_TO_VECTOR('[0]'), {repeated('1.5', 16383)});",
        f"INSERT INTO {db}.t VALUES (2, NULL, NULL, NULL);",
        f"INSERT INTO {db}.t VALUES (3, STRING_TO_VECTOR('[1,2,3,4]'), "
        f"TO_VECTOR('[-1]'), {repeated('-0.125', 2048)});",
        f"USE {db}; INSERT INTO {db}.t (id, v) "
        + generated(10, 209, "n, STRING_TO_VECTOR(CONCAT('[', n, ',', "
                    "n / 7, ',', -n, ',', n * n, ']'))") + ";",
        f"UPDATE {db}.t SET v = STRING_TO_VECTOR('[0,0,0,0]'), "
        f"wide = NULL WHERE id = 1;",
        f"UPDATE {db}.t SET wide = {repeated('2', 16383)} WHERE id = 2;",
        f"DELETE FROM {db}.t WHERE id % 3 = 0;",
    ]


def vector_index() -> list:
    """Percona Server 9.7 HNSW vector indexes. The graph lives in hidden
    auxiliary tables that are never binlogged: a replica builds its own
    from the row events, including those of the in-place rebuilds."""
    db = PREFIX + "vector_index"
    moved = db + "_moved"
    # unique vectors, none of them zero (refused by a cosine index); in
    # cosine, no two rows point the same way (the third component is 1)
    l2 = ("n, STRING_TO_VECTOR(CONCAT('[', n, ',', n % 7, ',', n % 13, "
          "',1]')), CONCAT('row-', n)")
    cosine = ("n, STRING_TO_VECTOR(CONCAT('[', n % 11 + 1, ',', n, ',1,', "
              "n % 3, ']'))")
    return [
        f"CREATE DATABASE {db};",
        f"CREATE DATABASE {moved};",
        f"CREATE TABLE {db}.l2 (id BIGINT UNSIGNED PRIMARY KEY, "
        f"v VECTOR(4) NOT NULL, note VARCHAR(20), "
        f"VECTOR KEY vk (v) TYPE hnsw (M = 8)) ENGINE=InnoDB;",
        f"USE {db}; BEGIN; INSERT INTO {db}.l2 {generated(1, 500, l2)}; "
        "COMMIT;",
        # a changed vector gets a fresh label in the graph
        f"UPDATE {db}.l2 SET v = STRING_TO_VECTOR(CONCAT('[', id, ',', "
        f"id % 5, ',0,2]')) WHERE id % 10 = 0;",
        f"DELETE FROM {db}.l2 WHERE id % 17 = 0;",
        f"BEGIN; INSERT INTO {db}.l2 VALUES (100000, "
        f"STRING_TO_VECTOR('[9,9,9,9]'), 'rolled back'); ROLLBACK;",
        f"CREATE TABLE {db}.cos (id BIGINT UNSIGNED PRIMARY KEY, "
        f"v VECTOR(4) NOT NULL, "
        f"VECTOR KEY vk (v) TYPE hnsw (M = 4, metric = cosine)) "
        f"ENGINE=InnoDB;",
        f"USE {db}; INSERT INTO {db}.cos {generated(1, 300, cosine)};",
        # the first vector index added to a table with rows rebuilds it in
        # place; then a rebuild, a drop and re-add in one statement, and
        # a copying rebuild
        f"CREATE TABLE {db}.later (id BIGINT UNSIGNED PRIMARY KEY, "
        f"v VECTOR(4) NOT NULL, note VARCHAR(20)) ENGINE=InnoDB;",
        f"USE {db}; INSERT INTO {db}.later {generated(1, 400, l2)};",
        f"ALTER TABLE {db}.later ADD VECTOR KEY vk (v) TYPE hnsw (M = 6), "
        f"ALGORITHM=INPLACE;",
        f"USE {db}; INSERT INTO {db}.later {generated(401, 450, l2)};",
        f"OPTIMIZE TABLE {db}.later;",
        f"ALTER TABLE {db}.later DROP INDEX vk, "
        f"ADD VECTOR KEY vk (v) TYPE hnsw (M = 8);",
        f"ALTER TABLE {db}.later ENGINE=InnoDB, ALGORITHM=COPY;",
        # a FULLTEXT index beside it: the rebuilds run as COPY
        f"CREATE TABLE {db}.ft (id BIGINT UNSIGNED PRIMARY KEY, "
        f"v VECTOR(4) NOT NULL, note VARCHAR(20), FULLTEXT (note)) "
        f"ENGINE=InnoDB;",
        f"USE {db}; INSERT INTO {db}.ft {generated(1, 200, l2)};",
        f"ALTER TABLE {db}.ft ADD VECTOR KEY vk (v) TYPE hnsw (M = 4), "
        f"ALGORITHM=COPY;",
        # dropping the last vector index rebuilds the table without the
        # hidden label column
        f"CREATE TABLE {db}.dropped (id BIGINT UNSIGNED PRIMARY KEY, "
        f"v VECTOR(4) NOT NULL, note VARCHAR(20), "
        f"VECTOR KEY vk (v) TYPE hnsw (M = 4)) ENGINE=InnoDB;",
        f"USE {db}; INSERT INTO {db}.dropped {generated(1, 100, l2)};",
        f"ALTER TABLE {db}.dropped DROP INDEX vk;",
        f"CREATE TABLE {db}.gone (id BIGINT UNSIGNED PRIMARY KEY, "
        f"v VECTOR(4) NOT NULL, VECTOR KEY vk (v) TYPE hnsw (M = 4)) "
        f"ENGINE=InnoDB;",
        f"INSERT INTO {db}.gone VALUES (1, STRING_TO_VECTOR('[1,2,3,4]'));",
        f"DROP TABLE {db}.gone;",
        # renames within the schema and across (the aux moves along),
        # TRUNCATE (the aux comes back empty)
        f"RENAME TABLE {db}.l2 TO {db}.l2_renamed;",
        f"RENAME TABLE {db}.cos TO {moved}.cos;",
        f"INSERT INTO {moved}.cos VALUES (1000, "
        f"STRING_TO_VECTOR('[5,1,1,1]'));",
        f"TRUNCATE TABLE {db}.ft;",
        f"USE {db}; INSERT INTO {db}.ft {generated(1000, 1099, l2)};",
    ]


KINDS = {"types": types, "row_images": row_images,
         "partial_json": partial_json, "compression": compression,
         "statement": statement, "ddl": ddl, "xa": xa, "large": large,
         "savepoints": savepoints, "charsets": charsets, "tagged": tagged,
         "empty": empty, "vector": vector, "vector_index": vector_index,
         "rows_query": rows_query, "row_metadata": row_metadata,
         "load_data": load_data, "gipk": gipk, "stmt_vars": stmt_vars}
# the databases each kind compares ('empty' only adds GTIDs)
KIND_DATABASES = {name: [PREFIX + name] for name in KINDS}
KIND_DATABASES["empty"] = []
KIND_DATABASES["vector_index"].append(PREFIX + "vector_index_moved")
# probes of a vector index: the stored vectors looked up through it
VECTOR_PROBES = 5


def query(server, text: str) -> list:
    return [line.split("\t") for line in server.sql(text).splitlines()
            if line]


def describe(server, database: str) -> dict:
    """What the comparison looks at in one database."""
    state = {}
    for name, kind in query(
            server, "SELECT TABLE_NAME, TABLE_TYPE FROM "
            "information_schema.TABLES WHERE TABLE_SCHEMA = "
            f"'{database}' ORDER BY TABLE_NAME"):
        if kind == "VIEW":
            definition = server.sql(
                "SELECT VIEW_DEFINITION FROM information_schema.VIEWS WHERE "
                f"TABLE_SCHEMA = '{database}' AND TABLE_NAME = '{name}'")
            state[f"view {name}"] = definition.strip()
            continue
        create = show_create(server, f"{database}.{name}", True)
        count = server.sql(f"SELECT COUNT(*) FROM {database}.{name}").strip()
        checksum = server.sql(
            f"CHECKSUM TABLE {database}.{name}").split("\t")[-1].strip()
        state[f"table {name}"] = {"create": create, "rows": count,
                                  "checksum": checksum}
        if "my_row_id" in create:
            # a generated invisible primary key, as a replica with it
            # hidden shows the table
            state[f"table {name} (gipk hidden)"] = {
                "create": show_create(server, f"{database}.{name}", False),
                "columns": server.sql(
                    "SET SESSION show_gipk_in_create_table_and_information_"
                    "schema = OFF; SELECT GROUP_CONCAT(COLUMN_NAME ORDER BY "
                    "ORDINAL_POSITION) FROM information_schema.COLUMNS WHERE "
                    f"TABLE_SCHEMA = '{database}' AND TABLE_NAME = "
                    f"'{name}'").strip()}
        if "VECTOR KEY" in create:
            state[f"vector index {name}"] = vector_index_state(
                server, f"{database}.{name}", create)
    return state | other_objects(server, database)


def show_create(server, table: str, gipk_shown: bool) -> str:
    """SHOW CREATE TABLE without the AUTO_INCREMENT counter; a generated
    invisible primary key shown or not (8.0.30+, whatever the server's
    global setting)."""
    setting = ("SET SESSION show_gipk_in_create_table_and_information_schema"
               f" = {'ON' if gipk_shown else 'OFF'}; "
               if server.version() >= (8, 0, 30) else "")
    create = server.sql(f"{setting}SHOW CREATE TABLE {table}")
    return re.sub(r" AUTO_INCREMENT=\d+", "",
                  create.split("\t", 1)[1]).strip()


def vector_index_state(server, table: str, create: str) -> dict:
    """CHECK TABLE of a vector-indexed table, and what its index finds for
    a few stored vectors: each one itself (the graphs of the source and a
    replica differ, so only an exact match is compared)."""
    check = server.sql(f"CHECK TABLE {table}").strip().splitlines()
    # SHOW CREATE TABLE prints the index as
    # VECTOR KEY `vk` (`v`) USING `hnsw` (`M`=8, ..., `metric`=`cosine`)
    metric = "COSINE" if "`metric`=`cosine`" in create else "EUCLIDEAN"
    found = []
    for row_id, value in query(
            server, f"SELECT id, VECTOR_TO_STRING(v) FROM {table} "
            f"ORDER BY id LIMIT {VECTOR_PROBES}"):
        nearest = server.sql(
            f"SELECT id FROM {table} ORDER BY DISTANCE(v, "
            f"STRING_TO_VECTOR('{value}'), '{metric}') LIMIT 1").strip()
        found.append(f"{row_id}->{nearest}")
    plan = server.sql(
        f"EXPLAIN FORMAT=TREE SELECT id FROM {table} ORDER BY DISTANCE(v, "
        f"STRING_TO_VECTOR('[1,1,1,1]'), '{metric}') LIMIT 3")
    return {"check": check[-1].split("\t")[-1] if check else "",
            "found": found,
            # the ANN path: "-> Vector index search on <table> using vk"
            "index_used": "Vector index search" in plan}


def other_objects(server, database: str) -> dict:
    """The routines and triggers of one database."""
    state = {}
    for name, kind in query(
            server, "SELECT ROUTINE_NAME, ROUTINE_TYPE FROM "
            "information_schema.ROUTINES WHERE ROUTINE_SCHEMA = "
            f"'{database}' ORDER BY ROUTINE_NAME"):
        state[f"{kind.lower()} {name}"] = "present"
    for name, event in query(
            server, "SELECT TRIGGER_NAME, EVENT_MANIPULATION FROM "
            "information_schema.TRIGGERS WHERE TRIGGER_SCHEMA = "
            f"'{database}' ORDER BY TRIGGER_NAME"):
        state[f"trigger {name}"] = event
    return state


def databases(server) -> list:
    return [row[0] for row in query(
        server, "SELECT SCHEMA_NAME FROM information_schema.SCHEMATA WHERE "
        f"SCHEMA_NAME LIKE '{PREFIX}%' ORDER BY SCHEMA_NAME")]


def differences(source, replica, database: str) -> dict:
    """The keys of one database whose state differs (source, replica)."""
    try:
        expected = describe(source, database)
        got = describe(replica, database)
    except RuntimeError as error:
        return {"error": str(error).splitlines()[0][:300]}
    found = {}
    for key in sorted(set(expected) | set(got)):
        if expected.get(key) != got.get(key) or (
                key.startswith("vector index ") and
                not healthy(got.get(key))):
            found[key] = {"source": str(expected.get(key))[:300],
                          "replica": str(got.get(key))[:300]}
    return found


def healthy(index: dict) -> bool:
    """A replica's vector index passes CHECK TABLE, is used and finds each
    probe itself."""
    return (index is not None and index["check"] == "OK" and
            index["index_used"] and bool(index["found"]) and
            all(probe.split("->")[0] == probe.split("->")[1]
                for probe in index["found"]))


def caught_up(source, replica, gtid_mode: bool, marker: int) -> bool:
    """Waits until the replica holds the marker row (and, in GTID mode,
    the source's GTID_EXECUTED)."""
    source_executed = executed(source) if gtid_mode else ""
    deadline = time.monotonic() + CATCH_UP_SECONDS
    while time.monotonic() < deadline:
        try:
            has_marker = replica.sql(
                f"SELECT COUNT(*) FROM {PREFIX}marker.m WHERE id = "
                f"{marker}").strip() == "1"
        except RuntimeError:
            has_marker = False
        if has_marker and (not gtid_mode or same_set(
                replica, executed(replica), source_executed)):
            return True
        if thread_errors(replica):
            return False
        time.sleep(1)
    return False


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


def compare(source, replica, gtid_mode: bool, marker: int,
            kinds: dict) -> tuple:
    """(the phase's result, each kind's differences)."""
    reached = caught_up(source, replica, gtid_mode, marker)
    errors = thread_errors(replica)
    per_kind = {name: {database: found for database in
                       KIND_DATABASES[name]
                       if (found := differences(source, replica, database))}
                for name, status in kinds.items() if status == "written"}
    extra = sorted(set(databases(replica)) - set(databases(source)))
    phase = {"caught_up": reached, "errors": errors,
             "extra_databases": extra}
    if gtid_mode:
        phase["gtid_executed_equal"] = same_set(
            replica, executed(replica), executed(source))
    # each kind's differences fail that kind's own case; the phase checks
    # what is common to all of them, and lists which kinds differ
    phase["kinds_with_differences"] = sorted(
        name for name, found in per_kind.items() if found)
    phase["ok"] = (reached and not errors and not extra and
                   phase.get("gtid_executed_equal", True))
    return phase, per_kind


def run(args) -> list:
    work = args.workdir
    gtid_mode = args.mode == "gtid"
    source = harness.MySQLServer(args.mysql_basedir, work / "source",
                                 args.port, gtid_mode, server_id=1)
    replica = harness.MySQLServer(args.mysql_basedir, work / "replica",
                                  args.port + 10, gtid_mode, server_id=10)
    harness.SERVER = source
    s3 = None
    if args.storage == "s3":
        s3 = harness.S3Storage(args.s3_endpoint, args.s3_bucket,
                               args.s3_bucket_dir, args.s3_access_key,
                               args.s3_secret_key,
                               f"variety-{args.mode}-{os.getpid()}")
    binsrv = harness.BinlogServer(args.binsrv, work / "binsrv", args.port,
                                  gtid_mode, s3)
    if args.encrypted or args.rewrite:
        # every configuration written (also start_pull's) is encrypted /
        # in rewrite mode
        write_config = binsrv.write_config

        def write_changed_config():
            write_config()
            config = json.loads(binsrv.config_path.read_text())
            if args.encrypted:
                config["keyring"] = {"uri": f"file://{KEYRING}"}
                config["storage"]["encryption"] = dict(ENCRYPTION)
            if args.rewrite:
                config["replication"]["rewrite"] = dict(REWRITE)
            binsrv.config_path.write_text(json.dumps(config, indent=2))

        binsrv.write_config = write_changed_config
    binsrv.reset()
    binsrv.checkpoint_size = "1"
    pull_port = args.port + 2
    start = ("SOURCE_AUTO_POSITION=1" if gtid_mode else
             "SOURCE_LOG_FILE='binlog.000001', SOURCE_LOG_POS=4")
    replay_start = (f"SOURCE_AUTO_POSITION=0, SOURCE_LOG_FILE="
                    f"'{REWRITE['base_file_name']}.000001', SOURCE_LOG_POS=4"
                    if args.rewrite else start)
    results = []
    pull = None
    source.start()
    replica.start()
    try:
        source.reset()
        for database in databases(source):
            source.sql(f"DROP DATABASE {database}")
        source.reset()
        replica.sql("STOP REPLICA; RESET REPLICA ALL;")
        if replica.version() >= (8, 0, 30):
            # neither may change what the replica applies (the gipk kind)
            replica.sql("SET GLOBAL show_gipk_in_create_table_and_information"
                        "_schema = OFF; SET GLOBAL "
                        "sql_generate_invisible_primary_key = ON;")
        for database in databases(replica):
            replica.sql(f"DROP DATABASE {database}")
        source.sql(f"CREATE DATABASE {PREFIX}marker; CREATE TABLE "
                   f"{PREFIX}marker.m (id INT PRIMARY KEY) ENGINE=InnoDB;")
        pull = replication.start_pull(binsrv, pull_port)
        replication.replicate_from_pull(replica, pull_port, gtid_mode, start)

        version = source.version()
        wanted = args.kinds.split(",") if args.kinds else list(KINDS)
        kinds = {}
        for name in wanted:
            if name in ("tagged", "empty") and not gtid_mode:
                kinds[name] = "skipped: GTID mode only"
                continue
            if name == "tagged" and version < (8, 3, 0):
                kinds[name] = "skipped: tagged GTIDs need MySQL 8.3"
                continue
            try:
                variety.run_sql(source, KINDS[name]())
                kinds[name] = "written"
            except RuntimeError as error:
                message = str(error).splitlines()[0][:200]
                kinds[name] = ("skipped: " if UNSUPPORTED.search(message)
                               else "failed: ") + message
            source.sql("FLUSH BINARY LOGS")
        source.sql(f"INSERT INTO {PREFIX}marker.m VALUES (1)")

        live, live_kinds = compare(source, replica, gtid_mode, 1, kinds)
        results.append({"case": "live", **live})
        print(json.dumps(results[-1]), flush=True)

        # everything again, from the storage, into a reset replica
        drops = " ".join(f"DROP DATABASE IF EXISTS {database};"
                         for database in databases(replica))
        replication.replicate_from_pull(
            replica, pull_port, gtid_mode, replay_start,
            f"SET SESSION SQL_LOG_BIN = 0; {drops} "
            "SET SESSION SQL_LOG_BIN = 1;")
        source.sql(f"INSERT INTO {PREFIX}marker.m VALUES (2)")
        replay, replay_kinds = compare(source, replica, gtid_mode, 2, kinds)
        replay["pull_alive"] = pull.poll() is None
        if args.rewrite:
            stored = sorted(path.name for path in binsrv.storage.glob(
                f"{REWRITE['base_file_name']}.0*") if path.suffix != ".json")
            replay["rewritten_binlogs"] = len(stored)
            replay["ok"] = replay["ok"] and len(stored) > 1
        replay["ok"] = replay["ok"] and replay["pull_alive"]
        results.append({"case": "replay", **replay})
        print(json.dumps(results[-1]), flush=True)

        for name, status in kinds.items():
            result = {"case": name, "status": status}
            if status == "written":
                result["live"] = live_kinds[name]
                result["replay"] = replay_kinds[name]
                result["ok"] = not live_kinds[name] and \
                    not replay_kinds[name] and live["caught_up"] and \
                    replay["caught_up"]
            else:
                result["ok"] = status.startswith("skipped")
            results.append(result)
            print(json.dumps(result), flush=True)
    finally:
        if pull is not None and pull.poll() is None:
            pull.terminate()
            pull.wait(timeout=120)
        source.stop()
        replica.stop()
    if s3 is not None and all(result.get("ok") for result in results):
        # the objects live in a shared bucket; a failed run keeps them

        shutil.rmtree(binsrv.storage, ignore_errors=True)
    return results


def main():
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    parser.add_argument("--mysql-basedir", type=Path, required=True)
    parser.add_argument("--binsrv", type=Path, required=True)
    parser.add_argument("--workdir", type=Path, required=True)
    parser.add_argument("--port", type=int, default=24010)
    parser.add_argument("--mode", choices=["position", "gtid"],
                        default="gtid")
    parser.add_argument("--encrypted", action="store_true",
                        help="encrypt the storage")
    parser.add_argument("--rewrite", action="store_true",
                        help="GTID mode: store the binlogs in rewrite mode")
    parser.add_argument("--storage", choices=["file", "s3"], default="file")
    parser.add_argument("--s3-endpoint", default="127.0.0.1:9000")
    parser.add_argument("--s3-bucket", default="pbs-mtr")
    parser.add_argument("--s3-bucket-dir", type=Path,
                        help="the directory holding the bucket's objects")
    parser.add_argument("--s3-access-key", default="pbsaccesskey")
    parser.add_argument("--s3-secret-key", default="pbs/secret+key=1")
    parser.add_argument("--kinds", default="",
                        help="comma-separated kinds (default: all)")
    args = parser.parse_args()
    if args.rewrite and args.mode != "gtid":
        parser.error("--rewrite needs --mode gtid (rewrite mode is GTID-only)")
    args.mysql_basedir = args.mysql_basedir.expanduser()
    args.binsrv = args.binsrv.expanduser()
    args.workdir = args.workdir.expanduser().resolve()
    args.workdir.mkdir(parents=True, exist_ok=True)
    global KEYRING
    KEYRING = args.workdir / "keyring.json"
    variety.WORKDIR = args.workdir
    keyring = json.loads(KEYRING_SOURCE.read_text())
    keyring["keys"] = [key for key in keyring["keys"] if key["id"] == "alpha"]
    KEYRING.write_text(json.dumps(keyring, indent=2))
    if args.storage == "s3":
        if args.s3_bucket_dir is None:
            parser.error("--storage s3 needs --s3-bucket-dir")
        args.s3_bucket_dir = args.s3_bucket_dir.expanduser().resolve()
    results = run(args)
    (args.workdir / "results.json").write_text(json.dumps(results, indent=2))
    return 0 if all(result.get("ok") for result in results) else 1


if __name__ == "__main__":
    sys.exit(main())
