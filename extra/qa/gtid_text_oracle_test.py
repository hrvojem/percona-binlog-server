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

"""GTID set text: MySQL is the oracle for what binlog_server parses.

The other harnesses check binlog_server's answers against binlog_server's
own idea of a GTID set, so a text that PBS reads differently from MySQL
goes unseen. Here every GTID set text is given to both: MySQL decides with
GTID_SUBTRACT(text, '') (an error is a rejection, the result is the
canonical set), binlog_server through one of two entry points ('--mode'):

  search    'binlog_server search_by_gtid_set <config> <text>', the
            command an operator types the set into. Nothing echoes the set
            it parsed, so the storage it searches is written for each text
            (crafted binlog metadata, no binlog data: the searches read
            the metadata only): one binlog per piece of MySQL's set (every
            interval split into its first GNO, its inner GNOs and its last
            GNO), then for each UUID/tag of the set one binlog with the
            rest of 1..2^63-1. PBS agrees when it answers success with
            exactly the piece binlogs: its set is inside MySQL's and
            touches every piece. A text MySQL rejects must get "cannot
            parse GTID set" (anything else - a list, "cannot be covered" -
            means PBS read some set out of it).
  metadata  the 'added_gtids' of a binlog's metadata file (the same text
            parser, behind a stream read), read back with
            'binlog_server list', which prints the set PBS parsed. PBS
            agrees when it prints MySQL's set, or, for a text MySQL
            rejects, leaves the binlog out of the list (the querying
            commands skip metadata they cannot read).

The texts: a fixed corpus (one or more texts for each feature: tags in
both cases, 32/33 characters long, starting with a digit or '_';
whitespace before and after every token; separators doubled, missing,
trailing; empty intervals, reversed ranges; GNO 0, 2^63-1, 2^63, 2^64 and
beyond, leading zeros; duplicate, overlapping, adjacent intervals; several
UUIDs, upper-case UUIDs; trailing text; non-ASCII digits and spaces) and
'--examples' random texts built from the same pieces with '--seed'.

Every disagreement is put into a class by trying repairs on the text
(GNOs brought into range, tags in lower case, the space before a comma
removed, the longest prefix MySQL accepts, one whitespace run removed,
...): the class is the first repair after which PBS and MySQL agree. Each
class is then shrunk (characters and chunks removed, UUIDs replaced by
short ones) to a minimal text that still disagrees in the same way, and
reported once, with the number of texts in it, MySQL's and PBS's answers
for the minimal text and, in search mode, the set 'list' shows for it.
The classes of known bugs:
  trailing_text_ignored   Tomislav PBT-001: 'U:1x' is read as 'U:1';
  space_before_comma      Tomislav PBT-001: 'U:1 , V:2' is read as 'U:1';
  tag_case                Tomislav PBT-004: tags are case-sensitive;
  gno_out_of_range        ticket 3 (PBS-70): GNO 0 and GNOs above 2^63-1
                          are accepted (a GNO past 2^64 wraps).
They are reported on every run (ok when no text fell into them); any other
class is a new one. Tags need MySQL 8.3 or later; with an older server the
texts with tags are left out.

A JSON line per class ({"case": <class>, "ok": ..., ...}), then a summary
line; the texts and both answers go to result.json. Exit 1 if any class
failed. Example:

  PYTHONPATH=~/ws/qa/pylib python3 gtid_text_oracle_test.py \\
    --mysql-basedir ~/ws/dist/mysql-8.4.8-linux-glibc2.28-x86_64-minimal \\
    --binsrv ~/ws/percona-binlog-server-build-debug_gcc14/binlog_server \\
    --workdir ~/ws/qa/gtid-text-oracle --mode search
"""

import argparse
import json
import os
import random
import re
import shutil
import subprocess
import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

import fetch_crash_test as harness  # noqa: E402

INT64_MAX = 2 ** 63 - 1
# the largest GNO MySQL accepts: it reads a GNO as a signed 64-bit number
# and wants it below GNO_END (INT64_MAX)
MAX_GNO = INT64_MAX - 1
PARSE_ERROR = "cannot parse GTID set"
COMMAND_TIMEOUT_SECONDS = 30
UUID_RE = re.compile(r"[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-"
                     r"[0-9a-fA-F]{4}-[0-9a-fA-F]{12}")
U = "3e11fa47-71ca-11e1-9e33-c80aa9429562"
V = "b0f1d2c3-0000-4000-8000-00000000000a"
W = "00000000-0000-0000-0000-000000000001"
# the UUIDs a shrunk example is given ('U', 'V', 'W' in the report)
SHORT_UUIDS = ["11111111-1111-1111-1111-111111111111",
               "22222222-2222-2222-2222-222222222222",
               "33333333-3333-3333-3333-333333333333"]
UNRELATED = "ffffffff-ffff-ffff-ffff-ffffffffffff"

KNOWN = {
    "trailing_text_ignored": "Tomislav PBT-001",
    "space_before_comma": "Tomislav PBT-001",
    "tag_case": "Tomislav PBT-004",
    "gno_out_of_range": "ticket 3 (PBS-70)",
}

# -- the texts -----------------------------------------------------------

CORPUS = [
    # plain
    "", f"{U}:1", f"{U}:1-5", f"{U}:1-5:7-9", f"{U}:1-5,{V}:3",
    f"{U}:1-5, {V}:3", f"{U}:1-5,\n{V}:3", f"{U}:1-5,\t {V}:3",
    # case
    f"{U.upper()}:1-3", f"{U[:8].upper()}{U[8:]}:2",
    # tags
    f"{U}:a:1", f"{U}:A:1", f"{U}:Tag:1-3", f"{U}:tag:1,{U}:TAG:2",
    f"{U}:_x:1", f"{U}:_:1", f"{U}:1a:1", f"{U}:{'t' * 32}:1",
    f"{U}:{'t' * 33}:1", f"{U}:{'T' * 32}:1", f"{U}:a_1:1:b:2",
    f"{U}:a:1:2-3", f"{U}:1:a:2:3", f"{U}:a:1,{U}:1",
    f"{U}:a-b:1", f"{U}:a:", f"{U}:a", f"{U}:é:1", f"{U}:aé:1",
    # whitespace in every position
    f" {U}:1", f"{U}:1 ", f"{U} :1", f"{U}: 1", f"{U}:1 -2", f"{U}:1- 2",
    f"{U}:1 :2", f"{U}:1: 2", f"{U}:1 ,{V}:2", f"{U}:1, {V}:2",
    f"{U}:1 , {V}:2", f"\t{U}:1\n", f"\n", " ", f"{U}:a :1", f"{U}: a:1",
    f"{U}:1 ", f" {U}:1", f"{U}:1,　{V}:2", f"{U}:1\v",
    f"{U}:1\f,{V}:2", f"{U}:1\r\n",
    # separators
    f"{U}:1,", f"{U}:1,,{V}:2", f",{U}:1", f"{U}::1", f"{U}:1:", f"{U}:",
    f"{U}", f"{U}:1;{V}:2", f"{U};1", f"{U}:1,{V}", f"{U}:1,{V}:",
    # intervals
    f"{U}:1-", f"{U}:-1", f"{U}:1--2", f"{U}:1-2-3", f"{U}:5-3",
    f"{U}:3-3", f"{U}:1-3:2-5", f"{U}:1-3:4-5", f"{U}:1:1:1",
    f"{U}:7:1-3", f"{U}:1-3,{U}:2-6", f"{U}:+1", f"{U}:007-010",
    # GNO bounds
    f"{U}:0", f"{U}:0-5", f"{U}:{MAX_GNO}", f"{U}:1-{MAX_GNO}",
    f"{U}:{MAX_GNO - 1}-{MAX_GNO}", f"{U}:{INT64_MAX}",
    f"{U}:1-{INT64_MAX}", f"{U}:{INT64_MAX + 1}",
    f"{U}:1-{INT64_MAX + 1}", f"{U}:{2 ** 64 - 1}", f"{U}:{2 ** 64}",
    f"{U}:{2 ** 64 + 1}", f"{U}:1-{2 ** 64 + 5}", f"{U}:{10 ** 30}",
    f"{U}:{'0' * 25}1", f"{U}:0x10", f"{U}:010", f"{U}:08",
    # trailing text, junk
    f"{U}:1x", f"{U}:1 x", f"{U}:1-2x", f"{U}:a:1#", f"{U}:1 junk",
    f"{U}:1é", f"{U}:1,x", "x", "1", ":1",
    # malformed UUIDs
    f"{U[:-1]}:1", f"{U}0:1", f"{U.replace('-', '')}:1",
    f"{U[:8]}{U[9:]}:1", f"g{U[1:]}:1", f"{{{U}}}:1",
    # non-ASCII digits
    f"{U}:١", f"{U}:１", f"{U}:1-٢",
]


def gno_text(rng: random.Random) -> str:
    choice = rng.random()
    if choice < 0.6:
        return str(rng.choice([1, 2, 3, 4, 5, 7, 10, 11, 100, 1000]))
    if choice < 0.8:
        return str(rng.randint(1, 10 ** 6))
    if choice < 0.88:
        return str(rng.choice([MAX_GNO - 1, MAX_GNO, INT64_MAX,
                               INT64_MAX + 1,
                               2 ** 64 - 1, 2 ** 64, 2 ** 64 + 3, 10 ** 25,
                               0]))
    if choice < 0.93:
        return "0" * rng.randint(1, 3) + str(rng.randint(1, 50))
    return rng.choice(["", "+1", "-1", "١", "２", "1e3", "0x10",
                       "1.5", "x"])


def interval_text(rng: random.Random) -> str:
    lower = gno_text(rng)
    choice = rng.random()
    if choice < 0.45:
        return lower
    try:
        value = int(lower)
    except ValueError:
        return f"{lower}-{gno_text(rng)}"
    if choice < 0.6:
        return f"{lower}-{value + rng.randint(1, 20)}"
    if choice < 0.7:
        return f"{lower}-{value}"
    if choice < 0.78:
        return f"{lower}-{max(value - rng.randint(1, 3), 0)}"
    if choice < 0.85:
        return f"{lower}-"
    return f"{lower}-{gno_text(rng)}"


def tag_text(rng: random.Random) -> str:
    return rng.choice([
        "a", "b", "Ab", "AB", "ab", "tag", "Tag", "TAG", "_", "_x", "x_1",
        "t" * 32, "T" * 32, "t" * 33, "1a", "9", "a-b", "é", "a b",
        "a" * rng.randint(2, 40)])


def uuid_text(rng: random.Random) -> str:
    uuid = rng.choice([U, V, W])
    choice = rng.random()
    if choice < 0.88:
        return uuid
    if choice < 0.95:
        return uuid.upper() if rng.random() < 0.5 else (
            uuid[:4].upper() + uuid[4:])
    return rng.choice([uuid[:-1], uuid + "0", uuid.replace("-", ""),
                       "g" + uuid[1:], uuid[:8] + uuid[9:]])


def uuid_set_text(rng: random.Random) -> str:
    parts = [uuid_text(rng)]
    for _ in range(rng.choice([1, 1, 1, 2, 2, 3, 4])):
        if rng.random() < 0.2:
            parts.append(tag_text(rng))
        parts.append(interval_text(rng))
    separators = [rng.choice([":"] * 30 + ["::", ";", "", ": "])
                  for _ in parts[1:]]
    text = parts[0]
    for separator, part in zip(separators, parts[1:]):
        text += separator + part
    return text


SPACES = [" ", " ", " ", "\t", "\n", "\r", "\v", "\f", "  ", " ",
          "　", "\r\n"]


def random_text(rng: random.Random) -> str:
    sets = [uuid_set_text(rng) for _ in range(rng.choice([1, 1, 2, 2, 3]))]
    text = sets[0]
    for item in sets[1:]:
        text += rng.choice([",", ",", ", ", ",\n", " ,", " , ", ",,", ";",
                            ",\t"]) + item
    if rng.random() < 0.3:
        # whitespace at a token boundary
        for _ in range(rng.randint(1, 2)):
            places = [0, len(text)] + [
                index for index, character in enumerate(text)
                if character in ":-,"] + [
                index + 1 for index, character in enumerate(text)
                if character in ":-,"]
            place = rng.choice(places)
            text = text[:place] + rng.choice(SPACES) + text[place:]
    if rng.random() < 0.12:
        text += rng.choice(["x", " x", ",", ":", "-", "#", "é", " ",
                            "\n", "0x", ")", ", "])
    if rng.random() < 0.05:
        text = rng.choice(["", " ", ",", ":"]) + text
    return text.replace("\0", "")


# -- the canonical text form (MySQL's and PBS's output) --------------------

def parse_canonical(text: str) -> "frozenset | None":
    """{(uuid, tag, lower, upper)} of a GTID set in canonical form (what
    MySQL and PBS print), None when the text is not in that form."""
    text = text.replace("\n", "").replace(" ", "")
    if not text:
        return frozenset()
    result = set()
    for uuid_set in text.split(","):
        parts = uuid_set.split(":")
        if not UUID_RE.fullmatch(parts[0]) or len(parts) < 2:
            return None
        tag = ""
        for part in parts[1:]:
            match = re.fullmatch(r"(\d+)(?:-(\d+))?", part)
            if match is None:
                if not re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*", part):
                    return None
                tag = part
                continue
            lower = int(match[1])
            upper = int(match[2]) if match[2] else lower
            result.add((parts[0].lower(), tag, lower, upper))
    return frozenset(result)


def canonical_text(gtids: frozenset) -> str:
    """The MySQL text of a set of (uuid, tag, lower, upper), whose
    intervals are disjoint and not adjacent."""
    by_uuid = {}
    for uuid, tag, lower, upper in gtids:
        by_uuid.setdefault(uuid, {}).setdefault(tag, []).append(
            (lower, upper))
    parts = []
    for uuid in sorted(by_uuid):
        text = uuid
        for tag in sorted(by_uuid[uuid]):
            if tag:
                text += ":" + tag
            for lower, upper in sorted(by_uuid[uuid][tag]):
                text += f":{lower}" if lower == upper else \
                    f":{lower}-{upper}"
        parts.append(text)
    return ",".join(parts)


def short(text: str) -> str:
    """A text with its UUIDs written as U, V, W (for the report)."""
    names = {}

    def name(match):
        uuid = match[0].lower()
        if uuid not in names:
            names[uuid] = "UVWXYZ"[len(names)] if len(names) < 6 else uuid
        return names[uuid] if match[0] == match[0].lower() else \
            names[uuid] + "(upper case)"
    return UUID_RE.sub(name, text)


# -- the oracle: MySQL ------------------------------------------------------

CANON_FUNCTION = """DELIMITER //
DROP FUNCTION IF EXISTS qa.gtid_canon//
CREATE FUNCTION qa.gtid_canon(input LONGTEXT CHARSET utf8mb4)
  RETURNS LONGTEXT CHARSET utf8mb4 NO SQL DETERMINISTIC
BEGIN
  DECLARE result LONGTEXT CHARSET utf8mb4 DEFAULT NULL;
  DECLARE CONTINUE HANDLER FOR SQLEXCEPTION
  BEGIN
    GET DIAGNOSTICS CONDITION 1 @qa_error = MESSAGE_TEXT;
    SET result = CONCAT('!', @qa_error);
  END;
  SET result = GTID_SUBTRACT(input, '');
  RETURN result;
END//
DELIMITER ;
"""


class MySQLOracle:
    """GTID_SUBTRACT(text, '') through one long-lived mysql client: one
    query per text, one line of output per query."""

    def __init__(self, server: harness.MySQLServer):
        self.server = server
        self.client = [str(server.basedir / "bin" / "mysql"),
                       "--no-defaults", f"--socket={server.socket}",
                       "-uroot", "-N", "-B", "--unbuffered",
                       "--default-character-set=utf8mb4"]
        server.sql("CREATE DATABASE IF NOT EXISTS qa")
        subprocess.run(self.client, input=CANON_FUNCTION, text=True,
                       check=True, capture_output=True)
        self.process = None
        self.cache = {}
        self.queries = 0

    def _start(self):
        self.process = subprocess.Popen(
            self.client, stdin=subprocess.PIPE, stdout=subprocess.PIPE,
            stderr=subprocess.PIPE, text=True, bufsize=1)

    def ask(self, text: str) -> tuple:
        """(True, canonical text) or (False, MySQL's error)."""
        if text in self.cache:
            return self.cache[text]
        if self.process is None or self.process.poll() is not None:
            self._start()
        data = text.encode("utf-8").hex()
        self.process.stdin.write(
            f"SELECT HEX(qa.gtid_canon(CONVERT(X'{data}' USING utf8mb4)));\n")
        self.process.stdin.flush()
        line = self.process.stdout.readline()
        self.queries += 1
        if not line:
            error = self.process.stderr.read()
            self.process = None
            raise RuntimeError(f"mysql client ended: {error[-500:]}")
        line = line.strip()
        if line == "NULL":
            answer = (False, "NULL")
        else:
            value = bytes.fromhex(line).decode("utf-8", errors="replace")
            if value.startswith("!"):
                answer = (False, value[1:])
            else:
                answer = (True, value.replace("\n", ""))
        self.cache[text] = answer
        return answer

    def close(self):
        if self.process is not None and self.process.poll() is None:
            self.process.stdin.close()
            self.process.wait(timeout=30)


# -- binlog_server --------------------------------------------------------

class Pbs:
    """binlog_server's querying commands on storages written by hand."""

    def __init__(self, binary: Path, workdir: Path, template: dict):
        self.binary = binary
        self.workdir = workdir
        self.template = template
        self.runs = 0
        self.cache = {}
        self.fixture_key = None
        self.search_dir = workdir / "st-search"
        self.echo_dir = workdir / "st-echo"
        self.search_config = self.config(self.search_dir, "search")
        self.echo_config = self.config(self.echo_dir, "echo")

    def config(self, storage: Path, name: str) -> Path:
        config = json.loads(json.dumps(self.template["config"]))
        config["storage"] = {"backend": "file", "uri": f"file://{storage}"}
        config["logger"]["file"] = str(self.workdir / f"{name}.log")
        path = self.workdir / f"{name}.json"
        path.write_text(json.dumps(config, indent=2))
        return path

    def write_storage(self, storage: Path, records: list) -> list:
        """A storage of binlogs whose metadata hold the 'added_gtids' of
        'records' (texts), no binlog data. Returns their names."""
        shutil.rmtree(storage, ignore_errors=True)
        storage.mkdir(parents=True)
        for name, data in self.template["storage_files"].items():
            (storage / name).write_bytes(data)
        names = []
        lines = []
        for number, added in enumerate(records, 1):
            name = f"{harness.BINLOG_BASE_NAME}.{number:06d}"
            names.append(name)
            lines.append(self.template["index_line"].replace(
                self.template["first_name"], name))
            metadata = dict(self.template["metadata"])
            metadata["previous_gtids"] = ""
            metadata["added_gtids"] = added
            (storage / (name + ".json")).write_text(json.dumps(metadata))
        (storage / "binlog.index").write_text("".join(
            line + "\n" for line in lines))
        return names

    def run(self, config: Path, command: str, *arguments: str) -> dict:
        self.runs += 1
        argv = [str(self.binary), command, str(config), *arguments]
        record = {}
        try:
            completed = subprocess.run(
                argv, capture_output=True, timeout=COMMAND_TIMEOUT_SECONDS,
                check=False)
        except subprocess.TimeoutExpired:
            return {"exit": "timeout", "status": None, "message": None,
                    "result": None, "raw": ""}
        output = completed.stdout.decode(errors="replace").strip()
        try:
            answer = json.loads(output)
        except ValueError:
            answer = None
        record["exit"] = completed.returncode
        if isinstance(answer, dict):
            record.update(status=answer.get("status"),
                          message=answer.get("message"),
                          result=answer.get("result"), raw="")
        else:
            record.update(status=None, message=None, result=None,
                          raw=(output + completed.stderr.decode(
                              errors="replace"))[-400:])
        return record

    # -- the search_by_gtid_set entry point ---------------------------------
    def fixture(self, canonical: "frozenset | None") -> tuple:
        """Writes the search storage for MySQL's set (None: MySQL
        rejected the text) and returns (names of the piece binlogs, all
        names, label of every binlog)."""
        records = []
        labels = []
        pieces = 0
        if canonical:
            for uuid, tag, lower, upper in sorted(canonical):
                prefix = f"{uuid}:{tag}:" if tag else f"{uuid}:"
                if lower == upper:
                    split = [(lower, lower)]
                elif upper == lower + 1:
                    split = [(lower, lower), (upper, upper)]
                else:
                    split = [(lower, lower), (lower + 1, upper - 1),
                             (upper, upper)]
                for first, last in split:
                    text = prefix + (str(first) if first == last else
                                     f"{first}-{last}")
                    records.append(text)
                    labels.append(text)
            pieces = len(records)
            for uuid, tag in sorted({(uuid, tag) for uuid, tag, _, _ in
                                     canonical}):
                rest = []
                position = 1
                for _, _, lower, upper in sorted(
                        item for item in canonical
                        if item[0] == uuid and item[1] == tag):
                    if lower > position:
                        rest.append((position, lower - 1))
                    position = upper + 1
                if position <= MAX_GNO:
                    rest.append((position, MAX_GNO))
                if rest:
                    prefix = f"{uuid}:{tag}" if tag else uuid
                    text = prefix + "".join(
                        f":{first}" if first == last else f":{first}-{last}"
                        for first, last in rest)
                    records.append(text)
                    labels.append("rest of " + text)
        else:
            records.append(f"{UNRELATED}:1")
            labels.append("unrelated")
        key = tuple(records)
        if key != self.fixture_key:
            self.names = self.write_storage(self.search_dir, records)
            self.fixture_key = key
        self.labels = dict(zip(self.names, labels))
        return self.names[:pieces], self.names

    def search(self, text: str, canonical: "frozenset | None") -> dict:
        """PBS's verdict on 'text' against MySQL's set: 'agree' and a
        short 'answer'."""
        expected, _ = self.fixture(canonical)
        run = self.run(self.search_config, "search_by_gtid_set", text)
        if run["exit"] not in (0, 1) or run["status"] not in (
                "success", "warning", "error"):
            return {"agree": False, "died": True,
                    "answer": f"exit {run['exit']}, status "
                              f"{run['status']!r} {run['raw'][-200:]}"}
        if run["exit"] == 1:
            message = run["message"] or ""
            if PARSE_ERROR in message:
                return {"agree": canonical is None, "accepted": False,
                        "answer": "rejected (cannot parse GTID set)"}
            return {"agree": False, "accepted": True,
                    "answer": f"accepted; search answers '{message}'"}
        names = [entry.get("name") for entry in run["result"] or []]
        if canonical is None:
            return {"agree": False, "accepted": True,
                    "answer": f"accepted; search answers success with "
                              f"{len(names)} binlog(s)"}
        if names == expected:
            return {"agree": True, "accepted": True, "answer": "same set"}
        missing = [self.labels.get(name) for name in expected
                   if name not in names]
        extra = [self.labels.get(name) for name in names
                 if name not in expected]
        parts = []
        if missing:
            parts.append("lacks " + "; ".join(missing[:4]))
        if extra:
            parts.append("holds GTIDs of " + "; ".join(extra[:4]))
        return {"agree": False, "accepted": True,
                "answer": "accepted, other set: " + ", ".join(parts)}

    def check_fixture(self) -> "str | None":
        """Whether 'list' reads every binlog of the search storage."""
        run = self.run(self.search_config, "list")
        names = [entry.get("name") for entry in run["result"] or []]
        if names != self.names:
            return (f"the search storage is not read back: list shows "
                    f"{names}, written {self.names}")
        return None

    # -- the binlog metadata entry point (and the echo) ---------------------
    def echo(self, text: str) -> dict:
        """The set PBS reads from 'added_gtids': {'accepted': False} when
        'list' leaves the binlog out, else the text it prints."""
        self.write_storage(self.echo_dir, [text])
        run = self.run(self.echo_config, "list")
        if run["exit"] != 0 or not isinstance(run["result"], list):
            return {"died": run["exit"] not in (0, 1), "accepted": None,
                    "printed": f"list failed: exit {run['exit']} "
                               f"{run['message'] or run['raw'][-200:]}"}
        if not run["result"]:
            return {"accepted": False, "printed": None}
        printed = run["result"][0].get("added_gtids")
        return {"accepted": True, "printed": printed}


# -- comparing ------------------------------------------------------------

class Oracle:
    def __init__(self, mode: str, mysql: MySQLOracle, pbs: Pbs):
        self.mode = mode
        self.mysql = mysql
        self.pbs = pbs
        self.cache = {}

    def compare(self, pbs_text: str, mysql_text: "str | None" = None
                ) -> dict:
        """PBS on 'pbs_text' against MySQL on 'mysql_text' (default the
        same text)."""
        if mysql_text is None:
            mysql_text = pbs_text
        key = (pbs_text, mysql_text)
        if key in self.cache:
            return self.cache[key]
        accepted, value = self.mysql.ask(mysql_text)
        canonical = parse_canonical(value) if accepted else None
        if accepted and canonical is None:
            raise RuntimeError(f"cannot read MySQL's set {value!r}")
        result = {"mysql": value if accepted else f"rejected: {value}",
                  "mysql_accepts": accepted}
        if self.mode == "search":
            verdict = self.pbs.search(pbs_text, canonical)
            result.update(agree=verdict["agree"], pbs=verdict["answer"],
                          died=verdict.get("died", False),
                          pbs_accepts=verdict.get("accepted"))
        else:
            echo = self.pbs.echo(pbs_text)
            died = echo.get("died", False)
            if echo["accepted"] is None:
                agree = False
                answer = echo["printed"]
            elif not echo["accepted"]:
                agree = not accepted
                answer = "rejected (binlog left out of 'list')"
            else:
                printed = parse_canonical(echo["printed"] or "")
                agree = accepted and printed == canonical
                answer = f"accepted as {echo['printed']!r}"
            result.update(agree=agree, pbs=answer, died=died,
                          pbs_accepts=echo["accepted"])
        self.cache[key] = result
        return result

    def agrees(self, text: str) -> bool:
        return self.compare(text)["agree"]


def replace_numbers(text: str, function) -> str:
    """'function' applied to every decimal number that is not part of a
    UUID or of a tag."""
    def fix(match):
        if match[1] is None:
            return match[0]
        return function(match[1])
    return re.sub(UUID_RE.pattern + r"|[A-Za-z_][A-Za-z0-9_]*|(\d+)", fix,
                  text)


def repair_out_of_range(number: str) -> str:
    """GNO 0 and GNOs above INT64_MAX (PBS-70) brought into range."""
    value = int(number)
    if value == 0:
        return "1"
    if value > INT64_MAX:
        return str(MAX_GNO)
    return number


def repair_int64_max(number: str) -> str:
    return str(MAX_GNO) if int(number) == INT64_MAX else number


def repair_number_syntax(text: str) -> str:
    """No leading zeros and no '+' in front of a GNO: MySQL reads a GNO
    with strtoll(base 0), so '010' is 8, '0x10' 16 and '+1' 1 there."""
    text = re.sub(r"\+(?=\d)", "", text)
    text = re.sub(r"(?i)\b0x([0-9a-f]+)",
                  lambda match: str(int(match[1], 16)), text)
    return replace_numbers(
        text, lambda number: number.lstrip("0") or "0")


def drop_empty_uuid_sets(text: str) -> str:
    """The entries between commas that hold no GNO dropped."""
    if not text.strip():
        return text
    items = [item for item in text.split(",")
             if re.search(r":\s*\d", item)]
    return ",".join(items)


def drop_empty_intervals(text: str) -> str:
    """The intervals MySQL reads as empty ('5-3', '1-') dropped."""
    def fix(match):
        if match[2] == "" or int(match[2]) < int(match[1]):
            return ""
        return match[0]
    return re.sub(r":\s*(\d+)\s*-\s*(\d*)(?=\s*(?:[:,]|$))", fix, text)


def lower_tags(text: str) -> str:
    """Tags (letters after a ':') in lower case."""
    return re.sub(r"(?<=:)[A-Za-z_][A-Za-z0-9_]*",
                  lambda match: match[0].lower(), text)


def lower_uuids(text: str) -> str:
    return UUID_RE.sub(lambda match: match[0].lower(), text)


def space_runs(text: str) -> list:
    return [(match.start(), match.end())
            for match in re.finditer(r"\s+", text)]


def neighbour(character: str) -> str:
    if character == "":
        return "end"
    if character in ":,-":
        return {":": "colon", ",": "comma", "-": "dash"}[character]
    if character.isdigit():
        return "digit"
    if character.isalpha() or character == "_":
        return "letter"
    return "other"


def space_context(text: str, start: int, end: int) -> str:
    before = neighbour(text[start - 1] if start > 0 else "")
    after = neighbour(text[end] if end < len(text) else "")
    if start == 0:
        return "leading" if end < len(text) else "only"
    if end == len(text):
        return "trailing"
    return f"between_{before}_{after}"


class Classifier:
    """Puts a disagreement into a class: the first repair after which PBS
    and MySQL agree."""

    def __init__(self, oracle: Oracle):
        self.oracle = oracle
        self.cache = {}
        # the repairs a class was seen together with
        self.notes = {}
        self.prefixes = {}

    def classify(self, text: str) -> str:
        if text in self.cache:
            return self.cache[text]
        label = self._classify(text)
        self.cache[text] = label
        return label

    def _classify(self, text: str) -> str:
        result = self.oracle.compare(text)
        if result["agree"]:
            return "agree"
        if result["died"]:
            return "pbs_died"
        enabled = [name for name, _ in self.repairs()]
        applied, agreed = self.chain(text, enabled)
        if not agreed:
            verdict = ("mysql_rejects_pbs_accepts"
                       if not result["mysql_accepts"] else
                       "mysql_accepts_pbs_rejects"
                       if result["pbs_accepts"] is False else
                       "different_set")
            return "other_" + verdict
        # the repairs that are needed: leave out each one (the later ones
        # first, so that the earlier classes win) that the others do
        # without
        changed = True
        while changed:
            changed = False
            for name in reversed(applied):
                trial = [other for other in enabled if other != name]
                trial_applied, trial_agreed = self.chain(text, trial)
                if trial_agreed:
                    enabled, applied = trial, trial_applied
                    changed = True
                    break
        needed = applied
        # a new class wins over a known one, so that known bugs do not
        # hide it
        label = next((name for name in needed if name not in KNOWN),
                     needed[0] if needed else "other_unexplained")
        if label == "trailing_text_ignored" and self.rest_after_prefix(
                text).lstrip()[:1] == ",":
            label = "space_before_comma"
        if label == "whitespace_not_skipped":
            for start, end in space_runs(text):
                if end < len(text):
                    self.notes.setdefault(label, set()).add(
                        "at " + space_context(text, start, end))
        if len(needed) > 1:
            self.notes.setdefault(label, set()).add(
                "with " + "+".join(name for name in needed
                                   if name != label))
        return label

    def repairs(self) -> list:
        """(class, function(text) -> repaired text), in order."""
        mysql = self.oracle.mysql

        def same_for_mysql(function):
            # a repair that must not change MySQL's set
            def repair(text):
                repaired = function(text)
                if repaired == text:
                    return text
                before = mysql.ask(text)
                if before[0] and mysql.ask(repaired) == before:
                    return repaired
                return text
            return repair
        return [
            ("empty_interval", same_for_mysql(drop_empty_intervals)),
            ("gno_out_of_range",
             lambda text: replace_numbers(text, repair_out_of_range)),
            ("gno_int64_max",
             lambda text: replace_numbers(text, repair_int64_max)),
            ("gno_number_syntax", repair_number_syntax),
            ("uuid_case", lower_uuids),
            ("tag_case", lower_tags),
            ("space_before_comma",
             lambda text: re.sub(r"\s+(?=,)", "", text)),
            ("whitespace_not_skipped", same_for_mysql(
                lambda text: re.sub(r"\s+", "", text))),
            ("empty_uuid_set", same_for_mysql(drop_empty_uuid_sets)),
            ("trailing_text_ignored", self.prefix_pbs_reads),
        ]

    def chain(self, text: str, enabled: list) -> tuple:
        """Applies the enabled repairs in order, in up to three passes,
        until PBS and MySQL agree: (the repairs that changed the text,
        whether they agree)."""
        applied = []
        current = text
        for _ in range(3):
            before = current
            for name, function in self.repairs():
                if name not in enabled:
                    continue
                repaired = function(current)
                if repaired != current:
                    if name not in applied:
                        applied.append(name)
                    current = repaired
                    if self.oracle.agrees(current):
                        return applied, True
            if current == before:
                break
        return applied, False

    def prefix_pbs_reads(self, text: str) -> str:
        """The longest prefix whose MySQL set is the set PBS reads from
        the whole text (the text itself when there is none)."""
        if text in self.prefixes:
            return self.prefixes[text]
        found = text
        # only for a text MySQL rejects: what MySQL reads after a prefix
        # is not junk
        if self.oracle.compare(text)["pbs_accepts"] and \
                not self.oracle.mysql.ask(text)[0]:
            tried = set()
            for end in range(len(text) - 1, 0, -1):
                accepted, value = self.oracle.mysql.ask(text[:end])
                if not accepted or value in tried:
                    continue
                tried.add(value)
                if self.oracle.compare(text, text[:end])["agree"]:
                    found = text[:end]
                    break
                if len(tried) >= 40:
                    break
        self.prefixes[text] = found
        return found

    def rest_after_prefix(self, text: str) -> str:
        return text[len(self.prefix_pbs_reads(text)):]


def shrink(text: str, keep, budget: int = 1500) -> str:
    """A short text for which keep(text) still holds: UUIDs replaced by
    1111..., 2222..., numbers made small, chunks and single characters
    removed."""
    calls = [0]

    def try_keep(candidate: str) -> bool:
        if calls[0] >= budget:
            return False
        calls[0] += 1
        return keep(candidate)

    def smaller_numbers(text: str) -> str:
        for match in reversed(list(re.finditer(r"\d{2,}", text))):
            if any(uuid.start() <= match.start() < uuid.end()
                   for uuid in UUID_RE.finditer(text)):
                continue
            for value in ("1", "2", "9"):
                candidate = (text[:match.start()] + value +
                             text[match.end():])
                if try_keep(candidate):
                    text = candidate
                    break
        return text

    # UUIDs to short ones
    uuids = []
    for match in UUID_RE.finditer(text):
        if match[0].lower() not in uuids:
            uuids.append(match[0].lower())
    for index, uuid in enumerate(uuids[:len(SHORT_UUIDS)]):
        replacement = SHORT_UUIDS[index]
        candidate = re.sub(re.escape(uuid), lambda match: (
            replacement if match[0] == match[0].lower() else
            replacement.upper()), text, flags=re.IGNORECASE)
        if candidate != text and try_keep(candidate):
            text = candidate
    text = smaller_numbers(text)
    # delete chunks (ddmin-like), from large to single characters
    size = max(len(text) // 2, 1)
    while size >= 1:
        start = 0
        changed = False
        while start < len(text):
            candidate = text[:start] + text[start + size:]
            if candidate != text and try_keep(candidate):
                text = candidate
                changed = True
            else:
                start += size
        if not changed:
            size //= 2
    return smaller_numbers(text)


def run(args) -> int:
    work = args.workdir
    started = time.monotonic()
    server = harness.MySQLServer(args.mysql_basedir, work / "mysql",
                                 args.port, True, server_id=1)
    binsrv = harness.BinlogServer(args.binsrv, work / "binsrv", args.port,
                                  True)
    binsrv.reset()
    harness.SERVER = server
    harness.BINSRV = binsrv
    results = []
    lines = []
    mysql = None
    server.start()
    try:
        version = server.version()
        server.reset()
        # a real storage, for the format of its metadata files
        process = binsrv.start_fetch()
        _, stderr = process.communicate(
            timeout=harness.FETCH_TIMEOUT_SECONDS)
        if process.returncode != 0:
            raise RuntimeError(f"fetch exited with {process.returncode}: "
                               f"{stderr.decode(errors='replace')[-500:]}"
                               f"\n{binsrv.log_tail()}")
        storage = binsrv.storage
        index_lines = [line for line in
                       (storage / "binlog.index").read_text().splitlines()
                       if line]
        first_name = Path(index_lines[0]).name
        template = {
            "config": json.loads(binsrv.config_path.read_text()),
            "storage_files": {
                path.name: path.read_bytes()
                for path in storage.iterdir()
                if path.is_file() and not path.name.startswith(
                    harness.BINLOG_BASE_NAME + ".")},
            "index_line": index_lines[0], "first_name": first_name,
            "metadata": json.loads(
                (storage / (first_name + ".json")).read_text())}
        mysql = MySQLOracle(server)
        pbs = Pbs(args.binsrv, work, template)
        oracle = Oracle(args.mode, mysql, pbs)
        classifier = Classifier(oracle)

        # the fixture itself must be read back whole
        sanity = oracle.compare(f"{U}:1-5:7,{V}:a:3-9")
        fixture_problem = (pbs.check_fixture() if args.mode == "search"
                           else None)
        if version >= (8, 3, 0) and not sanity["agree"]:
            fixture_problem = (fixture_problem or
                               f"a plain set disagrees: {sanity}")
        setup = {"mysql_version": ".".join(map(str, version)),
                 "mode": args.mode, "seed": args.seed,
                 "examples": args.examples, "cases": args.cases,
                 "fixture_problem": fixture_problem}
        print(json.dumps({"setup": setup}), flush=True)
        if fixture_problem:
            results.append({"case": "fixture", "ok": False,
                            "why": fixture_problem})
            print(json.dumps(results[-1]), flush=True)
            return 1

        texts = []
        if "corpus" in args.cases:
            texts += CORPUS
        if "random" in args.cases:
            rng = random.Random(args.seed)
            texts += [random_text(rng) for _ in range(args.examples)]
        if version < (8, 3, 0):
            # no tags before 8.3: MySQL rejects every tagged text, which
            # says nothing about PBS's reading of tags
            texts = [text for text in texts
                     if not re.search(r":\s*[A-Za-z_]", text)]
        classes = {}
        agreed = 0
        for text in texts:
            comparison = oracle.compare(text)
            line = {"text": text, **comparison}
            if comparison["agree"]:
                agreed += 1
            else:
                label = classifier.classify(text)
                line["class"] = label
                classes.setdefault(label, []).append(text)
            lines.append(line)

        def disagree_same(label):
            def keep(candidate):
                return (not oracle.compare(candidate)["agree"] and
                        classifier.classify(candidate) == label)
            return keep

        labels = list(KNOWN) + sorted(label for label in classes
                                      if label not in KNOWN)
        for label in labels:
            members = classes.get(label, [])
            result = {"case": label, "ok": not members,
                      "texts": len(members),
                      "ticket": KNOWN.get(label, "NEW")}
            if members:
                # the shortest, ASCII preferred
                first = min(members, key=lambda text: (
                    any(ord(character) > 127 for character in text),
                    len(text)))
                example = shrink(first, disagree_same(label))
                comparison = oracle.compare(example)
                result.update(
                    example=example, example_short=short(example),
                    mysql=short(comparison["mysql"]),
                    pbs=short(comparison["pbs"]),
                    first_text=first)
                if args.mode == "search" and "\n" not in example:
                    echo = pbs.echo(example)
                    result["pbs_parse"] = (
                        short(echo["printed"]) if echo["accepted"] else
                        "rejected" if echo["accepted"] is False else
                        echo["printed"])
                if label in classifier.notes:
                    result["notes"] = sorted(classifier.notes[label])
                result["more_examples"] = [
                    short(text) for text in sorted(members, key=len)[1:4]]
            results.append(result)
            print(json.dumps(result), flush=True)
        failures = [result for result in results if not result["ok"]]
        summary = {
            "cases": len(results), "failures": len(failures),
            "failed": [result["case"] for result in failures],
            "new": [result["case"] for result in failures
                    if result["ticket"] == "NEW"],
            "texts": len(texts), "agreed": agreed,
            "mysql_queries": mysql.queries, "pbs_runs": pbs.runs,
            "mode": args.mode, "seed": args.seed,
            "seconds": round(time.monotonic() - started),
            "passed": not failures}
        print(json.dumps(summary), flush=True)
        (work / "result.json").write_text(json.dumps(
            {"setup": setup, "classes": results, "summary": summary,
             "texts": lines}, indent=1, default=str))
        return 1 if failures else 0
    finally:
        if mysql is not None:
            mysql.close()
        server.stop()
        shutil.rmtree(work / "mysql", ignore_errors=True)


def main():
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    parser.add_argument("--mysql-basedir", type=Path, required=True)
    parser.add_argument("--binsrv", type=Path, required=True)
    parser.add_argument("--workdir", type=Path, required=True)
    parser.add_argument("--port", type=int, default=24100)
    parser.add_argument("--mode", choices=["search", "metadata"],
                        default="search",
                        help="the PBS entry point: the search_by_gtid_set "
                             "command or a binlog metadata file read back "
                             "with 'list'")
    parser.add_argument("--cases", nargs="*", choices=["corpus", "random"],
                        default=["corpus", "random"],
                        help="the texts: the fixed corpus, random ones")
    parser.add_argument("--examples", type=int, default=1500,
                        help="the number of random texts")
    parser.add_argument("--seed", type=int, default=1)
    args = parser.parse_args()
    args.mysql_basedir = args.mysql_basedir.expanduser()
    args.binsrv = args.binsrv.expanduser()
    args.workdir = args.workdir.expanduser().resolve()
    args.workdir.mkdir(parents=True, exist_ok=True)
    os.environ.setdefault("AWS_EC2_METADATA_DISABLED", "true")
    return run(args)


if __name__ == "__main__":
    sys.exit(main())
