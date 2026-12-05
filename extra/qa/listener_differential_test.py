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

"""Does the 'pull' listener answer like MySQL? A differential test.

The other listener harnesses check that 'pull' survives what a client sends;
this one checks that it answers the way a MySQL source holding the same
binlogs answers. A MySQL source gets a workload over several binlogs, 'fetch'
copies them (position mode: byte-identical files, checked as
fetch_crash_test.py checks them; gtid mode: rewrite mode, the same
transactions in other files), then 'pull' serves them with the server_id and
server_uuid of the source. Every probe is one conversation (log in, then the
same commands) held with both servers by the raw client of
listener_fuzz_test.py, and the answers are compared:

- 'statements_replica': the statements MySQL 8.0/8.4/9.7 replicas send in
  the handshake (rpl_replica.cc), those of the semi-synchronous replica plugin
  (semisync_replica_plugin.cc), of mysqlbinlog and of the mysql client: OK or
  ERR with the error code and SQLSTATE, and the resultset (column names,
  types, flags, character set, values).
- 'statements_old_replica': the texts of MySQL 5.7 replicas ('SET
  @master_heartbeat_period= ...' without the source_ variable and the like).
- 'statements_near_miss': near misses of those statements (case, spaces,
  comments, a trailing ';', odd heartbeat periods, 'SET NAMES' with no or an
  unknown character set, '@slave_uuid' with no value, other variables and
  statements a replica does not send).
- 'statements_line_feed': a handshake statement on the second line of a
  statement (Tomislav PBT-095).
- 'replica_conversation': the whole handshake of an 8.4 replica on one
  session, COM_REGISTER_SLAVE, then the dump a replica sends.
- 'binlog_dump_positions' (position mode): COM_BINLOG_DUMP (non-blocking)
  from position 4, from event starts and from the end of every binlog, and
  blocking from the end of the last one; the sequence of events, every
  header field, the bodies (the checksum is checked, not compared), the
  artificial ROTATE and FORMAT_DESCRIPTION, and how the dump ends.
- 'binlog_dump_errors': positions 0 to 3, inside events, past the end, 2^32-1
  and binlogs that do not exist; in gtid mode (other files) only the end of
  the dump is compared.
- 'binlog_dump_names': the first binlog as './<name>', '<dir>/<name>', in
  capitals, followed by a NUL, by a NUL and garbage, by a space.
- 'binlog_dump_flags': every flag combination with server_id 0 and another,
  from position 4 of the last binlog and of the first one (position mode).
- 'binlog_dump_checksum': the dump after @source_binlog_checksum = 'NONE' and
  without any declaration.
- 'heartbeat_v1', 'heartbeat_v2': a heartbeat period of 200 ms and an idle
  blocking dump without and with USE_HEARTBEAT_EVENT_V2: the heartbeat type
  and its fields (Tomislav PBT-048).
- 'binlog_dump_gtid_sets': COM_BINLOG_DUMP_GTID with generated GTID sets
  (empty, prefixes of the source's GTIDs, one more than the source has, gaps,
  another UUID, a tagged set), blocking and not: the error code and which
  transactions are sent, with their events.
- 'commands': COM_PING, COM_QUIT, COM_REGISTER_SLAVE (valid and cut short),
  COM_RESET_CONNECTION (and the checksum variable after it), a command after
  the end of a non-blocking dump.
- 'command_bytes': every command byte 0x00 to 0xFF with no body.

Fields that legitimately differ are normalised before the comparison, each
in one place with a comment (normalise_*): the server version, the time of
SELECT UNIX_TIMESTAMP() and of artificial events and heartbeats, the
number of heartbeats, ERR messages (codes and SQLSTATE are compared), and in
gtid mode the files, positions and preambles of the rewrite storage.

A difference is a problem when MySQL accepts a statement a real replica or
client sends and PBS refuses it, when PBS accepts what MySQL refuses, when
both refuse a statement a replica sends with different error codes (a
replica decides on the code), and for every difference of a dump or command.
"MySQL OK, PBS ERR" for statements no replica sends is recorded as
'unsupported', not a problem (PBS supports a subset). Differences are grouped
into classes; each class is reported once, with the smallest input that
shows it, and mapped to a known ticket where one is known ("known": ...;
otherwise "NEW").

--source-gtid with --mode position runs the source with GTID_MODE=ON while
PBS fetches in position mode (PBS-102 / PBS-175).

A JSON line per case, then a summary; exit 1 if any case failed. Example:

  PYTHONPATH=~/ws/qa/pylib python3 listener_differential_test.py \\
    --mysql-basedir ~/ws/dist/mysql-8.4.8-linux-glibc2.28-x86_64-minimal \\
    --binsrv ~/ws/build-merge-debug/binlog_server \\
    --workdir ~/ws/qa/listener-differential --mode position [--tls]
"""

import argparse
import fnmatch
import json
import os
import signal
import struct
import subprocess
import sys
import time
import uuid as uuid_module
import zlib
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

import fetch_crash_test as harness  # noqa: E402
import listener_command_fuzz_test as commands  # noqa: E402
import listener_fuzz_test as listener  # noqa: E402
import listener_login_test as login  # noqa: E402
from listener_fuzz_test import Listener, frame  # noqa: E402

WORKLOADS = commands.WORKLOADS
COM_QUERY = commands.COM_QUERY
COM_PING = commands.COM_PING
COM_QUIT = commands.COM_QUIT
COM_REGISTER_SLAVE = commands.COM_REGISTER_SLAVE
COM_RESET_CONNECTION = commands.COM_RESET_CONNECTION
NON_BLOCKING = commands.NON_BLOCKING
USE_HEARTBEAT_EVENT_V2 = commands.USE_HEARTBEAT_EVENT_V2
CHECKSUM_ON = commands.CHECKSUM_ON
com_query = commands.com_query
com_binlog_dump = commands.com_binlog_dump
com_binlog_dump_gtid = commands.com_binlog_dump_gtid
com_register_replica = commands.com_register_replica

ROTATE = 4
FDE = 15
HEARTBEAT = 27
HEARTBEAT_V2 = 41
GTID = 33
GTID_TAGGED = 42
PREVIOUS_GTIDS = 35
STOP = 3
EVENT_NAMES = {2: "QUERY", 3: "STOP", 4: "ROTATE", 15: "FDE", 16: "XID",
               19: "TABLE_MAP", 27: "HEARTBEAT", 29: "ROWS_QUERY",
               30: "WRITE_ROWS", 31: "UPDATE_ROWS", 32: "DELETE_ROWS",
               33: "GTID", 34: "ANONYMOUS_GTID", 35: "PREVIOUS_GTIDS",
               36: "TRANSACTION_CONTEXT", 37: "VIEW_CHANGE",
               38: "XA_PREPARE", 39: "PARTIAL_UPDATE_ROWS",
               40: "TRANSACTION_PAYLOAD", 41: "HEARTBEAT_V2",
               42: "GTID_TAGGED"}
LOG_EVENT_ARTIFICIAL_F = 0x20
HEARTBEAT_PERIOD_NS = 200_000_000
# a dump that sent nothing for this long idles (blocking at the end)
QUIET_SECONDS = 1.5
MAX_DUMP_EVENTS = 20_000
REPLICA_UUID = "6b1f9e52-0000-4000-8000-00000000d1ff"
FOREIGN_UUID = "aaaaaaaa-bbbb-cccc-dddd-eeeeeeeeeeee"

# the tickets a class of differences belongs to (see known_ticket())
PBT_037 = "Tomislav PBT-037"
PBT_048 = "Tomislav PBT-048"
PBT_095 = "Tomislav PBT-095"
PBS_103 = "ticket 31 (PBS-103)"
PBS_175 = "ticket 30 (PBS-102, PBS-175)"
TICKET_97 = "ticket 97"


# ---------------------------------------------------------------------------
# the two servers
# ---------------------------------------------------------------------------

class Endpoint:
    def __init__(self, name: str, port: int, tls: bool):
        self.name = name
        self.port = port
        self.tls = tls

    def session(self, timeout: float = 10.0) -> "Listener | None":
        """A logged-in client, or None if the login failed."""
        try:
            client = Listener("127.0.0.1", self.port, timeout=timeout)
        except OSError:
            return None
        logged_in = (client.tls_handshake() if self.tls
                     else client.handshake())
        if not logged_in:
            client.close()
            return None
        client.sent.clear()
        return client


# ---------------------------------------------------------------------------
# decoding answers
# ---------------------------------------------------------------------------

def lenenc_int(data: bytes, offset: int) -> "tuple[int | None, int]":
    first = data[offset]
    if first < 0xFB:
        return first, offset + 1
    if first == 0xFB:
        return None, offset + 1
    width = {0xFC: 2, 0xFD: 3, 0xFE: 8}.get(first, 0)
    return (int.from_bytes(data[offset + 1:offset + 1 + width], "little"),
            offset + 1 + width)


def lenenc_str(data: bytes, offset: int) -> "tuple[bytes | None, int]":
    length, offset = lenenc_int(data, offset)
    if length is None:
        return None, offset
    return data[offset:offset + length], offset + length


def decode_ok(body: bytes) -> dict:
    try:
        affected, offset = lenenc_int(body, 1)
        insert_id, offset = lenenc_int(body, offset)
        status, warnings = struct.unpack_from("<HH", body, offset)
        info = body[offset + 4:]
    except (IndexError, struct.error):
        return {"kind": "OK", "raw": body.hex()}
    return {"kind": "OK", "affected_rows": affected,
            "last_insert_id": insert_id, "status": status,
            "warnings": warnings, "info": info.decode(errors="replace")}


def decode_err(body: bytes) -> dict:
    code = int.from_bytes(body[1:3], "little")
    state, message = "", body[3:]
    if message[:1] == b"#":
        state, message = message[1:6].decode(errors="replace"), message[6:]
    return {"kind": "ERR", "code": code, "state": state,
            "message": message.decode(errors="replace")[:200]}


def decode_column(body: bytes) -> dict:
    offset = 0
    fields = []
    for _ in range(6):
        value, offset = lenenc_str(body, offset)
        fields.append((value or b"").decode(errors="replace"))
    _, offset = lenenc_int(body, offset)
    charset, length, ctype, flags, decimals = struct.unpack_from(
        "<HIBHB", body, offset)
    return {"name": fields[4], "org_name": fields[5], "table": fields[2],
            "charset": charset, "length": length, "type": ctype,
            "flags": flags, "decimals": decimals}


def frame_answer(read) -> dict:
    """The first frame of an answer to a command (not a resultset)."""
    if isinstance(read, str):
        return {"kind": read}
    body = read[1]
    if body[:1] == b"\xff":
        return decode_err(body)
    if body[:1] == b"\x00":
        return decode_ok(body)
    if commands.is_eof(body):
        return {"kind": "EOF"}
    return {"kind": "bytes", "hex": body[:32].hex(), "length": len(body)}


def ask(client: Listener, payload: bytes, timeout: float = 5.0) -> dict:
    """Sends one command; its answer: OK, ERR, a resultset (columns and
    rows), 'closed', 'timeout' or other bytes."""
    client.send(frame(0, payload))
    read = commands.read_frame(client, timeout)
    if isinstance(read, str) or read[1][:1] in (b"\x00", b"\xff") or \
            commands.is_eof(read[1]):
        return frame_answer(read)
    body = read[1]
    count, _ = lenenc_int(body, 0)
    if count is None or count == 0 or count > 4096 or \
            len(body) > 9:
        return {"kind": "bytes", "hex": body[:32].hex(), "length": len(body)}
    columns = []
    for _ in range(count):
        read = commands.read_frame(client, timeout)
        if isinstance(read, str):
            return {"kind": "resultset cut short", "after": read}
        try:
            columns.append(decode_column(read[1]))
        except (IndexError, struct.error):
            return {"kind": "resultset with a bad column", "hex":
                    read[1][:32].hex()}
    read = commands.read_frame(client, timeout)
    if isinstance(read, str) or not commands.is_eof(read[1]):
        return {"kind": "resultset without EOF after the columns"}
    rows = []
    for _ in range(1000):
        read = commands.read_frame(client, timeout)
        if isinstance(read, str):
            return {"kind": "resultset cut short", "after": read}
        body = read[1]
        if body[:1] == b"\xff":
            return {"kind": "resultset ended by ERR", **decode_err(body)}
        if commands.is_eof(body):
            return {"kind": "resultset", "columns": columns, "rows": rows,
                    "eof": body[1:].hex()}
        offset, row = 0, []
        while offset < len(body):
            value, offset = lenenc_str(body, offset)
            row.append(None if value is None
                       else value.decode(errors="replace"))
        rows.append(row)
    return {"kind": "resultset without an end"}


def parse_event(body: bytes) -> dict:
    """The fields of an event packet (the leading 0x00 included in
    'body')."""
    data = body[1:]
    timestamp, etype, server_id, size, log_pos, flags = struct.unpack_from(
        "<IBIIIH", data, 0)
    return {"timestamp": timestamp, "type": etype, "server_id": server_id,
            "size": size, "log_pos": log_pos, "flags": flags,
            "length": len(data), "data": data}


def read_dump(client: Listener, payload: bytes, seconds: float = 30.0,
              quiet: float = QUIET_SECONDS) -> dict:
    """Sends a dump command and reads its answer: the events, and how it
    ended ('ERR <code>', 'EOF', 'closed', 'idle' when nothing came for
    'quiet' seconds, 'open' when it streamed until 'seconds' passed);
    then whether the session still answers a COM_PING."""
    client.send(frame(0, payload))
    events = []
    end = {"kind": "open"}
    deadline = time.monotonic() + seconds
    while time.monotonic() < deadline and len(events) < MAX_DUMP_EVENTS:
        read = commands.read_frame(
            client, min(quiet, max(0.05, deadline - time.monotonic())))
        if read == "timeout":
            end = {"kind": "idle"}
            break
        if isinstance(read, str):
            end = {"kind": read}
            break
        body = read[1]
        if body[:1] == b"\x00" and len(body) >= 20:
            events.append(parse_event(body))
            continue
        end = frame_answer(read)
        break
    after = None
    if end["kind"] in ("EOF", "ERR", "idle"):
        try:
            after = ask(client, bytes([COM_PING]), timeout=2.0)["kind"]
        except OSError:
            after = "closed"
    return {"events": events, "end": end, "after": after}


# ---------------------------------------------------------------------------
# normalisation and comparison
# ---------------------------------------------------------------------------

def normalise_statement_answer(statement: bytes, answer: dict,
                               now: float) -> dict:
    """What may differ in a statement's answer, replaced by placeholders."""
    answer = json.loads(json.dumps(answer))
    if answer["kind"] == "ERR":
        # the messages differ in wording (PBS: "Syntax error"); the code
        # and the SQLSTATE are what a client acts on
        answer.pop("message", None)
    if answer["kind"] == "OK":
        # the info string of an OK packet is free text
        answer.pop("info", None)
    if answer["kind"] == "resultset":
        for row in answer["rows"]:
            for index, value in enumerate(row):
                column = answer["columns"][index]["name"].lower()
                if column in ("version()", "@@version_comment",
                              "@@version"):
                    # the server version string: PBS has its own
                    row[index] = "<version>"
                elif column == "unix_timestamp()" and value is not None \
                        and value.lstrip("-").isdigit() and \
                        abs(int(value) - now) <= 10:
                    # the clock of the two servers at two moments
                    row[index] = "<now>"
        for column in answer["columns"]:
            if column["name"].lower() in ("version()", "@@version_comment"):
                # the length of the column follows the version string
                column["length"] = "<length of the version>"
    return answer


def describe(answer: dict) -> str:
    kind = answer["kind"]
    if kind == "ERR":
        return f"ERR {answer['code']} ({answer.get('state', '')})" + (
            f" {answer['message'][:90]!r}" if answer.get("message") else "")
    if kind == "OK":
        return (f"OK (status {answer.get('status', '?'):#06x}, warnings "
                f"{answer.get('warnings')})"
                if isinstance(answer.get("status"), int) else "OK")
    if kind == "resultset":
        columns = ", ".join(
            f"{c['name']} type {c['type']} flags {c['flags']:#x} charset "
            f"{c['charset']} length {c['length']} table {c['table']!r} "
            f"org_name {c['org_name']!r} decimals {c['decimals']}"
            for c in answer["columns"])
        return f"resultset [{columns}] rows {answer['rows']}"
    return json.dumps(answer)[:200]


def event_name(etype: int) -> str:
    return EVENT_NAMES.get(etype, f"type {etype}")


def checksum_ok(event: dict) -> bool:
    data = event["data"]
    return len(data) >= 23 and zlib.crc32(data[:-4]) == \
        int.from_bytes(data[-4:], "little")


def rotate_fields(event: dict, checksum: bool) -> dict:
    body = event["data"][19:len(event["data"]) - (4 if checksum else 0)]
    return {"position": int.from_bytes(body[:8], "little"),
            "name": body[8:].decode(errors="replace")}


def heartbeat_fields(event: dict, checksum: bool) -> dict:
    body = event["data"][19:len(event["data"]) - (4 if checksum else 0)]
    if event["type"] == HEARTBEAT:
        return {"name": body.decode(errors="replace"),
                "position": event["log_pos"]}
    # HEARTBEAT_LOG_EVENT_V2: type, length, value fields
    fields, offset = {}, 0
    try:
        while offset < len(body):
            field = body[offset]
            length, offset = lenenc_int(body, offset + 1)
            value = body[offset:offset + (length or 0)]
            offset += length or 0
            # Heartbeat_event_v2: 1 the log name, 2 the position (itself
            # a length-encoded integer)
            if field == 1:
                fields["name"] = value.decode(errors="replace")
            elif field == 2:
                fields["position"] = lenenc_int(value, 0)[0]
            else:
                fields[f"field {field}"] = value.hex()
    except IndexError:
        fields["undecodable"] = body.hex()
    return fields


def normalise_events(events: list, checksum: bool) -> list:
    """The events of a dump as comparable dicts. Legitimate differences:
    - the timestamp of artificial events (LOG_EVENT_ARTIFICIAL_F) and of
      heartbeats is the time they were made;
    - the number of heartbeats in a row depends on timing: a run counts as
      one;
    - the checksum follows the bytes before it: it is checked, not
      compared."""
    result = []
    for event in events:
        artificial = bool(event["flags"] & LOG_EVENT_ARTIFICIAL_F)
        heartbeat = event["type"] in (HEARTBEAT, HEARTBEAT_V2)
        if heartbeat and result and result[-1]["type"] == event["type"]:
            continue
        data = event["data"]
        body = data[19:len(data) - (4 if checksum else 0)]
        item = {"type": event["type"],
                "timestamp": ("<made now>" if artificial or heartbeat
                              else event["timestamp"]),
                "server_id": event["server_id"], "size": event["size"],
                "log_pos": event["log_pos"], "flags": event["flags"],
                "length": event["length"],
                "checksum": ("valid" if not checksum or checksum_ok(event)
                             else "invalid"),
                "body": body}
        if event["type"] == ROTATE:
            item["rotate"] = rotate_fields(event, checksum)
        if heartbeat:
            item["heartbeat"] = heartbeat_fields(event, checksum)
            # the body of a heartbeat is compared as its fields
            item["body"] = b""
        result.append(item)
    return result


def first_difference(left: bytes, right: bytes) -> int:
    return next((index for index in range(min(len(left), len(right)))
                 if left[index] != right[index]),
                min(len(left), len(right)))


def short_events(events: list, limit: int = 6) -> str:
    parts = []
    for event in events[:limit]:
        text = event_name(event["type"])
        if "rotate" in event:
            text += f"({event['rotate']['name']}:{event['rotate']['position']})"
        if "heartbeat" in event:
            text += f"({event['heartbeat']})"
        if event["flags"] & LOG_EVENT_ARTIFICIAL_F:
            text += "[artificial]"
        parts.append(text)
    if len(events) > limit:
        parts.append(f"... {len(events)} events")
    return " ".join(parts)


def describe_end(dump: dict) -> str:
    end = dump["end"]
    text = describe(end) if end["kind"] in ("ERR", "OK") else end["kind"]
    return text + (f", then COM_PING: {dump['after']}"
                   if dump.get("after") else "")


def compare_dumps(mysql: dict, pbs: dict, checksum: bool,
                  structure: bool = True, end_only: bool = False) -> list:
    """(class key, detail) of each difference between two dumps.
    'structure': compare every event; otherwise only the transactions
    (gtid mode). 'end_only': only how the dumps end (another storage)."""
    differences = []
    my_end, pbs_end = mysql["end"], pbs["end"]
    end_key = lambda end: (f"ERR {end['code']}" if end["kind"] == "ERR"
                           else end["kind"])
    if end_key(my_end) != end_key(pbs_end):
        differences.append((
            f"end: MySQL {end_key(my_end)}, PBS {end_key(pbs_end)}",
            f"MySQL: {len(mysql['events'])} events, {describe_end(mysql)}; "
            f"PBS: {len(pbs['events'])} events, {describe_end(pbs)}"))
    elif mysql["after"] != pbs["after"]:
        differences.append((
            f"after the end: MySQL {mysql['after']}, PBS {pbs['after']}",
            f"COM_PING after {end_key(my_end)}"))
    if end_only:
        return differences
    if not structure:
        return differences + compare_transactions(mysql, pbs, checksum)
    left = normalise_events(mysql["events"], checksum)
    right = normalise_events(pbs["events"], checksum)
    # when the ends differ, the number of events is part of that class
    # (its detail has both counts): only the events both sent are compared
    ends_differ = bool(differences) and differences[0][0].startswith("end:")
    for index, (a, b) in enumerate(zip(left, right)):
        if a["type"] != b["type"]:
            differences.append((
                f"event sequence: MySQL {event_name(a['type'])}, PBS "
                f"{event_name(b['type'])}",
                f"event {index}: MySQL {short_events(left[index:])}; PBS "
                f"{short_events(right[index:])}"))
            return differences
        role = (" (artificial)" if a["flags"] & LOG_EVENT_ARTIFICIAL_F
                else "")
        name = event_name(a["type"]) + role
        for field in ("timestamp", "server_id", "size", "log_pos", "flags",
                      "length", "checksum", "rotate", "heartbeat"):
            if a.get(field) != b.get(field):
                differences.append((
                    f"{name}: {field}",
                    f"event {index}: MySQL {a.get(field)}, PBS "
                    f"{b.get(field)}"))
        if a["body"] != b["body"]:
            offset = first_difference(a["body"], b["body"])
            differences.append((
                f"{name}: body",
                f"event {index}: {len(a['body'])} / {len(b['body'])} bytes "
                f"after the header, first difference at body byte {offset}: "
                f"MySQL {a['body'][offset:offset + 8].hex()}, PBS "
                f"{b['body'][offset:offset + 8].hex()}"))
    if len(left) != len(right) and not ends_differ:
        index = min(len(left), len(right))
        differences.append((
            f"number of events: MySQL {'more' if len(left) > len(right) else 'fewer'}",
            f"MySQL {len(left)} events, PBS {len(right)}; from event "
            f"{index}: MySQL {short_events(left[index:])}; PBS "
            f"{short_events(right[index:])}"))
    return differences


def transactions(dump: dict, checksum: bool) -> list:
    """[(gtid, [(type, body)])]: the transactions of a dump; the files,
    positions and preambles (ROTATE, FORMAT_DESCRIPTION, PREVIOUS_GTIDS,
    STOP, heartbeats) are left out: the rewrite storage of gtid mode puts
    the same transactions in other files, at other positions."""
    result = []
    for event in dump["events"]:
        etype = event["type"]
        if etype in (ROTATE, FDE, PREVIOUS_GTIDS, STOP, HEARTBEAT,
                     HEARTBEAT_V2):
            continue
        data = event["data"]
        body = data[19:len(data) - (4 if checksum else 0)]
        if etype in (GTID, GTID_TAGGED):
            gtid = (str(uuid_module.UUID(bytes=body[1:17])) + ":" +
                    str(int.from_bytes(body[17:25], "little"))
                    if etype == GTID else "tagged " + body[:40].hex())
            result.append((gtid, []))
            # the GTID event itself: its body without the
            # last_committed / sequence_number fields, which are logical
            # clocks of the file the event is in
            body = body[:25]
        if not result:
            result.append(("<no GTID>", []))
        result[-1][1].append((etype, body))
    return result


def compare_transactions(mysql: dict, pbs: dict, checksum: bool) -> list:
    left = transactions(mysql, checksum)
    right = transactions(pbs, checksum)
    differences = []
    left_gtids = [gtid for gtid, _ in left]
    right_gtids = [gtid for gtid, _ in right]
    if left_gtids != right_gtids:
        missing = [g for g in left_gtids if g not in right_gtids]
        extra = [g for g in right_gtids if g not in left_gtids]
        differences.append((
            "transactions sent: " + ("PBS sends fewer" if missing and not extra
                                     else "PBS sends more" if extra and
                                     not missing else "other transactions"),
            f"MySQL {len(left_gtids)} ({compress(left_gtids)}), PBS "
            f"{len(right_gtids)} ({compress(right_gtids)})"))
        return differences
    for (gtid, a), (_, b) in zip(left, right):
        if [t for t, _ in a] != [t for t, _ in b]:
            differences.append((
                "events of a transaction",
                f"{gtid}: MySQL {[event_name(t) for t, _ in a]}, PBS "
                f"{[event_name(t) for t, _ in b]}"))
            break
        for (etype, x), (_, y) in zip(a, b):
            if x != y:
                differences.append((
                    f"{event_name(etype)} body in a transaction",
                    f"{gtid}: first difference at body byte "
                    f"{first_difference(x, y)}"))
                break
    return differences


def compress(gtids: list) -> str:
    """'uuid:1-5,7' for a list of 'uuid:n'."""
    if not gtids:
        return "none"
    if any(":" not in g for g in gtids):
        return ", ".join(gtids[:5])
    parts, previous = [], None
    for gtid in gtids:
        sid, gno = gtid.rsplit(":", 1)
        gno = int(gno)
        if previous and previous[0] == sid and previous[2] + 1 == gno:
            previous[2] = gno
            continue
        previous = [sid, gno, gno]
        parts.append(previous)
    return ",".join(f"{sid[:8]}:{lo}" + (f"-{hi}" if hi != lo else "")
                    for sid, lo, hi in parts)


PROBLEM, COSMETIC, UNSUPPORTED = "problem", "cosmetic", "unsupported"
# column metadata a client of the replication protocol does not act on (a
# replica reads the values as strings): a difference is cosmetic
COSMETIC_COLUMN_FIELDS = ("charset", "length", "flags", "decimals", "table",
                          "org_name", "type")


def compare_statement(statement: bytes, mysql: dict, pbs: dict, tag: str,
                      now: float) -> "tuple[str, str, str] | None":
    """(class, detail, severity) or None if the answers agree. Severity:
    PROBLEM, COSMETIC (a difference no client acts on) or UNSUPPORTED
    (MySQL answers a statement no replica sends, PBS refuses it)."""
    left = normalise_statement_answer(statement, mysql, now)
    right = normalise_statement_answer(statement, pbs, now)
    if left == right:
        return None
    detail = f"MySQL {describe(mysql)}; PBS {describe(pbs)}"
    sent_by_clients = tag in ("replica", "client")
    # an answer that is neither OK, ERR nor a resultset (COM_STATISTICS'
    # string) counts as an accepted command
    my_kind = "ERR" if left["kind"] == "ERR" else (
        "OK" if left["kind"] in ("OK", "resultset", "bytes")
        else left["kind"])
    pbs_kind = "ERR" if right["kind"] == "ERR" else (
        "OK" if right["kind"] in ("OK", "resultset", "bytes")
        else right["kind"])
    if my_kind == "OK" and pbs_kind == "ERR":
        return (f"MySQL OK, PBS ERR {right['code']} ({tag})", detail,
                PROBLEM if sent_by_clients else UNSUPPORTED)
    if my_kind == "ERR" and pbs_kind == "OK":
        return (f"MySQL ERR {left['code']}, PBS OK", detail, PROBLEM)
    if my_kind == "ERR" and pbs_kind == "ERR" and \
            left["code"] == right["code"]:
        return (f"ERR {left['code']}: SQLSTATE MySQL {left['state']}, PBS "
                f"{right['state']}", detail, COSMETIC)
    if my_kind == "ERR" and pbs_kind == "ERR":
        # a replica decides on the code (ER_UNKNOWN_SYSTEM_VARIABLE is
        # tolerated where other codes stop it)
        return (f"MySQL ERR {left['code']}, PBS ERR {right['code']} ({tag})",
                detail, PROBLEM if sent_by_clients else COSMETIC)
    if my_kind == "OK" and pbs_kind == "OK":
        if left["kind"] != right["kind"]:
            return (f"MySQL {left['kind']}, PBS {right['kind']}", detail,
                    PROBLEM if sent_by_clients or right["kind"] != "ERR"
                    else UNSUPPORTED)
        if left["kind"] == "OK":
            fields = [key for key in left if left[key] != right.get(key)]
            return (f"OK packet: {', '.join(fields)}", detail,
                    COSMETIC if fields == ["status"] else PROBLEM)
        found = []
        for a, b in zip(left["columns"], right["columns"]):
            for key in a:
                if a[key] != b.get(key):
                    # one class per field of the column definition, so
                    # that each is reported once, with its own example
                    found.append((
                        f"resultset column {key}: MySQL {a[key]}, PBS "
                        f"{b.get(key)}", detail,
                        COSMETIC if key in COSMETIC_COLUMN_FIELDS
                        else PROBLEM))
        rest = []
        if len(left["columns"]) != len(right["columns"]):
            rest.append("number of columns")
        if left["rows"] != right["rows"]:
            rest.append("values")
        if left["eof"] != right["eof"]:
            rest.append("EOF status")
        if rest:
            found.append((f"resultset: {', '.join(rest)}", detail, PROBLEM))
        return found
    # e.g. ERR against a closed session
    return (f"MySQL {my_kind}, PBS {pbs_kind}", detail,
            PROBLEM if sent_by_clients else COSMETIC)


def statement_differences(statement: bytes, mysql: dict, pbs: dict,
                          tag: str, now: float) -> list:
    """compare_statement() as a list of (class, detail, severity)."""
    found = compare_statement(statement, mysql, pbs, tag, now)
    if found is None:
        return []
    return found if isinstance(found, list) else [found]


# ---------------------------------------------------------------------------
# the test context
# ---------------------------------------------------------------------------

class Context:
    def __init__(self, args, binsrv):
        self.args = args
        self.binsrv = binsrv
        self.mysql = Endpoint("mysql", args.port, args.tls)
        self.pbs = Endpoint("pbs", args.port + 2, args.tls)
        self.pull = None
        self.server_id = 0
        self.server_uuid = ""
        self.gtid_mode = args.mode == "gtid" or args.source_gtid
        self.pbs_gtid = args.mode == "gtid"
        self.next_replica_id = 1000
        self.binlogs = []       # (name, size, [(offset, type, size)])
        self.source_gtids = ""  # @@gtid_executed of the source
        self.classes = {}       # (case, class) -> record

    def replica_id(self) -> int:
        # a new server_id for every dump: MySQL ends the dump of a
        # replica with the same server_id (kill_zombie_dump_threads)
        self.next_replica_id += 1
        return self.next_replica_id

    def both(self, conversation, pbs_conversation=None) -> "tuple":
        """Runs 'conversation(client)' on a new session with each server
        ('pbs_conversation' instead with PBS, if given)."""
        answers = []
        for endpoint in (self.mysql, self.pbs):
            client = endpoint.session()
            if client is None:
                answers.append({"kind": "login failed"})
                continue
            talk = conversation
            if endpoint is self.pbs and pbs_conversation is not None:
                talk = pbs_conversation
            try:
                answers.append(talk(client))
            finally:
                client.close()
            if endpoint is self.pbs and self.pull.poll() is not None:
                raise harness.Failure("pull ended: " + self.binsrv.log_tail())
        return tuple(answers)

    def record(self, case: str, key: str, detail: str, given: str,
               severity, known: "str | None", size: int):
        """One difference; a class keeps the smallest example ('size').
        'severity': PROBLEM, COSMETIC, UNSUPPORTED (True: PROBLEM)."""
        if severity is True:
            severity = PROBLEM
        entry = self.classes.get((case, key))
        if entry is None:
            entry = self.classes[(case, key)] = {
                "class": key, "count": 0, "severity": severity,
                "known": known or ("NEW" if severity == PROBLEM else None)}
        entry["count"] += 1
        inputs = entry.setdefault("inputs", [])
        if len(inputs) < 12 and given not in inputs:
            inputs.append(given)
        if "size" not in entry or size < entry["size"]:
            entry.update(size=size, input=given, detail=detail)

    def case_classes(self, case: str) -> list:
        return [{key: value for key, value in entry.items() if key != "size"}
                for (name, _), entry in self.classes.items() if name == case]


def start_pull(ctx: Context) -> subprocess.Popen:
    """login.start_pull() with the source's server_id and server_uuid, so
    that what the listener reports about itself can be compared."""
    binsrv = ctx.binsrv
    binsrv.write_config()
    config = json.loads(binsrv.config_path.read_text())
    config["replication_source"] = {
        "port": ctx.pbs.port, "server_id": ctx.server_id,
        "server_uuid": ctx.server_uuid,
        "read_timeout": 30, "write_timeout": 30,
        "require_secure_transport": False,
        "auth_rsa_private_key": str(listener.AUTH_RSA_PRIVATE_KEY),
        "authentication": {"user": listener.PULL_USER,
                           "password": listener.PULL_PASSWORD,
                           "plugin": "caching_sha2_password"}}
    if ctx.args.tls:
        config["replication_source"]["ssl"] = listener.SSL
    binsrv.config_path.write_text(json.dumps(config, indent=2))
    pull = subprocess.Popen(
        [str(binsrv.binary), "pull", str(binsrv.config_path)],
        stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
        env=dict(os.environ, AWS_EC2_METADATA_DISABLED="true"))
    deadline = time.monotonic() + 30
    while time.monotonic() < deadline:
        client = ctx.pbs.session(timeout=5.0)
        if client is not None:
            client.close()
            return pull
        if pull.poll() is not None:
            raise harness.Failure("pull exited before it listened\n" +
                                  binsrv.log_tail())
        time.sleep(0.3)
    pull.kill()
    raise harness.Failure("no login on pull in 30 s")


# ---------------------------------------------------------------------------
# statements
# ---------------------------------------------------------------------------

SLAVE_UUID = (b"SET @slave_uuid = '%s', @replica_uuid = '%s'" %
              (REPLICA_UUID.encode(), REPLICA_UUID.encode()))
HEARTBEAT_SET = (b"SET @master_heartbeat_period = 30000000000, "
                 b"@source_heartbeat_period = 30000000000")
CHECKSUM_GLOBAL = (b"SET @master_binlog_checksum = @@global.binlog_checksum, "
                   b"@source_binlog_checksum = @@global.binlog_checksum")
CHECKSUM_NONE = (b"SET @master_binlog_checksum = 'NONE', "
                 b"@source_binlog_checksum = 'NONE'")

# what MySQL 8.0 / 8.4 / 9.7 replicas send (rpl_replica.cc; the texts are in
# the mysqld binaries of all three), the semi-synchronous replica plugin
# (semisync_replica_plugin.cc), mysqlbinlog and the mysql client
STATEMENTS_REPLICA = [
    ("replica", b"SELECT UNIX_TIMESTAMP()"),
    ("replica", b"SELECT @@GLOBAL.SERVER_ID"),
    ("replica", HEARTBEAT_SET),
    ("replica", CHECKSUM_GLOBAL),
    ("replica", b"SELECT @source_binlog_checksum"),
    ("replica", b"SELECT @@GLOBAL.GTID_MODE"),
    ("replica", b"SELECT @@GLOBAL.SERVER_UUID"),
    ("replica", SLAVE_UUID),
    ("replica", b"SELECT @@global.rpl_semi_sync_source_enabled"),
    ("replica", b"SELECT @@global.rpl_semi_sync_master_enabled"),
    ("replica", b"SET @rpl_semi_sync_replica = 1, @rpl_semi_sync_slave = 1"),
    ("client", b"SELECT VERSION()"),
    ("client", CHECKSUM_NONE),
    ("client", b"select @@version_comment limit 1"),
    ("client", b"SET NAMES utf8mb4"),
]

# MySQL 5.7 replicas (rpl_slave.cc of 5.7)
STATEMENTS_OLD_REPLICA = [
    ("old_replica", b"SET @master_heartbeat_period= 30000000000"),
    ("old_replica", b"SET @master_binlog_checksum= @@global.binlog_checksum"),
    ("old_replica", b"SELECT @master_binlog_checksum"),
    ("old_replica", b"SET @slave_uuid= '%s'" % REPLICA_UUID.encode()),
    ("old_replica", b"SELECT @@GLOBAL.COLLATION_SERVER"),
    ("old_replica", b"SELECT @@GLOBAL.TIME_ZONE"),
]

STATEMENTS_NEAR_MISS = [
    # case, spaces, comments, terminators
    b"select @@global.server_id",
    b"select unix_timestamp()",
    b"SELECT @@global.gtid_mode",
    b"SELECT @@server_id",
    b"SELECT @@SERVER_UUID",
    b" SELECT @@GLOBAL.SERVER_ID",
    b"SELECT @@GLOBAL.SERVER_ID ",
    b"SELECT @@GLOBAL.SERVER_ID;",
    b"SELECT  @@GLOBAL.SERVER_ID",
    b"/* c */ SELECT @@GLOBAL.SERVER_ID",
    b"SELECT @@GLOBAL.SERVER_ID -- c",
    b"SELECT @@GLOBAL.SERVER_ID, @@GLOBAL.SERVER_UUID",
    b"SELECT @@GLOBAL.binlog_checksum",
    b"SELECT @@GLOBAL.GTID_EXECUTED",
    b"select version()",
    b"SELECT VERSION();",
    b"set @source_binlog_checksum = 'CRC32', @master_binlog_checksum = 'CRC32'",
    b"SET @source_binlog_checksum='CRC32', @master_binlog_checksum='CRC32'",
    b"SET @source_binlog_checksum = 'CRC32'",
    b"SET @source_binlog_checksum = 'BOGUS', @master_binlog_checksum = 'BOGUS'",
    b"SET @source_binlog_checksum= NULL",
    # heartbeat periods
    b"SET @master_heartbeat_period = 0, @source_heartbeat_period = 0",
    b"SET @master_heartbeat_period = 1",
    b"SET @source_heartbeat_period = 1000000000",
    b"SET @master_heartbeat_period = -1",
    b"SET @master_heartbeat_period = 1.5",
    b"SET @master_heartbeat_period = 18446744073709551616",
    b"SET @master_heartbeat_period = 'abc'",
    b"SET @master_heartbeat_period = 30000000000 junk",
    b"SET @master_heartbeat_period = 30000000000,",
    b"SET @master_heartbeat_period=30000000000",
    b"set @MASTER_HEARTBEAT_PERIOD = 30000000000",
    b"SET @master_heartbeat_period = 0x10",
    b"SET @master_heartbeat_period = 1e9",
    b"SET @master_heartbeat_period",
    # SET NAMES
    b"SET NAMES",
    b"SET NAMES utf8mb4 COLLATE utf8mb4_bin",
    b"SET NAMES nonexistent_charset",
    b"SET NAMES utf8mb4 junk junk",
    b"set names latin1",
    b"SET NAMES 'utf8mb4'",
    b"SET NAMESX utf8mb4",
    # the replica UUID
    b"SET @slave_uuid",
    b"SET @slave_uuid = ",
    b"SET @replica_uuid = 'a'",
    b"SET @slave_uuid := 'a'",
    b"SET @slave_uuid = 'a' junk",
    b"SET @slave_uuidx = 'a'",
    b"SET @slave_uuid = 'a'; DROP TABLE x",
    # other statements
    b"",
    b" ",
    b"SELECT 1",
    b"SHOW BINARY LOGS",
    b"SHOW BINARY LOG STATUS",
    b"SHOW MASTER STATUS",
    b"SHOW REPLICAS",
    b"SET SESSION wait_timeout = 3600",
    b"SET @x = 1",
    b"select * from tbl",
    b"KILL 1",
]

STATEMENTS_LINE_FEED = [
    b"SELECT 1\nSET NAMES utf8mb4",
    b"SELECT 1\nSET @slave_uuid = 'a'",
    b"SELECT 1\nSET @master_heartbeat_period = 1000000000",
    b"garbage\nSET @replica_uuid = 'a'",
    b"SET NAMES utf8mb4\nSELECT 1",
    b"SELECT @@GLOBAL.SERVER_ID\n",
    b"\nSELECT @@GLOBAL.SERVER_ID",
    b"SET\nNAMES utf8mb4",
    b"SELECT\n@@GLOBAL.SERVER_ID",
]


def known_statement_ticket(statement: bytes, key: str) -> "str | None":
    if statement == b"select * from tbl":
        return TICKET_97
    if "PBS OK" in key and b"\n" in statement.rstrip(b"\n"):
        return PBT_095
    if "PBS OK" in key:
        return PBS_103
    return None


def statements_case(statements: list, case: str):
    def run(ctx: Context) -> dict:
        compared = 0
        for tag, statement in statements:
            now = time.time()

            def conversation(client, statement=statement):
                return ask(client, com_query(statement))
            mysql, pbs = ctx.both(conversation)
            compared += 1
            for key, detail, severity in statement_differences(
                    statement, mysql, pbs, tag, now):
                if ("GTID_MODE" in statement.upper().decode(errors="replace")
                        and ctx.args.source_gtid and "values" in key):
                    known = PBS_175
                else:
                    known = known_statement_ticket(statement, key)
                ctx.record(case, key, detail, repr(statement), severity,
                           known, len(statement))
        return {"compared": compared}
    return run


def tagged(statements: list, tag: str = "near_miss") -> list:
    return [(tag, statement) for statement in statements]


# ---------------------------------------------------------------------------
# dumps
# ---------------------------------------------------------------------------

def dump_conversation(ctx: Context, payload: bytes,
                      declare: "bytes | None" = CHECKSUM_ON,
                      heartbeat_ns: int = 0, quiet: float = QUIET_SECONDS,
                      seconds: float = 30.0):
    def conversation(client):
        answers = {}
        if declare is not None:
            answers["declare"] = ask(client, com_query(declare))["kind"]
        if heartbeat_ns:
            answers["heartbeat"] = ask(client, com_query(
                b"SET @master_heartbeat_period = %d, "
                b"@source_heartbeat_period = %d" %
                (heartbeat_ns, heartbeat_ns)))["kind"]
        answers["dump"] = read_dump(client, payload, seconds, quiet)
        return answers
    return conversation


def dump_ticket(key: str) -> "str | None":
    if key.startswith("end: MySQL ERR 1236"):
        return PBT_037
    return None


def run_dump(ctx: Context, case: str, label: str, payload: bytes,
             checksum: bool = True, declare: "bytes | None" = CHECKSUM_ON,
             heartbeat_ns: int = 0, structure: bool = True,
             end_only: bool = False, quiet: float = QUIET_SECONDS,
             seconds: float = 30.0, known=dump_ticket,
             pbs_payload: "bytes | None" = None) -> dict:
    """'pbs_payload': a different request for PBS (the same dump of PBS's
    own binlog when its storage names binlogs differently)."""
    mysql, pbs = ctx.both(
        dump_conversation(ctx, payload, declare, heartbeat_ns, quiet,
                          seconds),
        None if pbs_payload is None else dump_conversation(
            ctx, pbs_payload, declare, heartbeat_ns, quiet, seconds))
    if "dump" not in mysql or "dump" not in pbs:
        ctx.record(case, "login failed", f"MySQL {mysql}, PBS {pbs}", label,
                   True, None, 0)
        return {}
    for step in ("declare", "heartbeat"):
        if mysql.get(step) != pbs.get(step):
            ctx.record(case, f"{step}: MySQL {mysql.get(step)}, PBS "
                       f"{pbs.get(step)}", "", label, True, None, 0)
    differences = compare_dumps(mysql["dump"], pbs["dump"], checksum,
                                structure, end_only)
    size = len(mysql["dump"]["events"]) + len(pbs["dump"]["events"])
    my_end, pbs_end = mysql["dump"]["end"], pbs["dump"]["end"]
    refused = my_end.get("code") == 1236 and pbs_end.get("code") != 1236
    both_refused = (my_end["kind"] == "ERR" and pbs_end["kind"] == "ERR" and
                    my_end["code"] == pbs_end["code"])
    for key, detail in differences:
        # a dump MySQL refuses with ER 1236 and PBS does not: whatever PBS
        # sends before it closes is part of the missing refusal; a dump both
        # refuse with the same error: the events before it (MySQL's
        # artificial ROTATE) do not change what the replica does
        ctx.record(case, key, detail, label,
                   COSMETIC if both_refused else PROBLEM,
                   PBT_037 if refused and known(key) is None else known(key),
                   size)
    return {"mysql": mysql["dump"], "pbs": pbs["dump"]}


def dump_label(name: bytes, position: int, flags: int, server_id: int) -> str:
    return (f"COM_BINLOG_DUMP {name.decode(errors='replace') or '<empty>'}:"
            f"{position} flags {flags:#x} server_id {server_id}")


def case_binlog_dump_positions(ctx: Context) -> dict:
    case = "binlog_dump_positions"
    count = 0
    for index, (name, size, events) in enumerate(ctx.binlogs):
        starts = [offset for offset, _, _ in events]
        positions = sorted({4, size} | set(starts[:4] if index else
                                           starts[:12]) | {starts[-1]})
        for position in positions:
            server_id = ctx.replica_id()
            run_dump(ctx, case, dump_label(name, position, NON_BLOCKING,
                                           server_id),
                     com_binlog_dump(position, NON_BLOCKING, server_id, name))
            count += 1
    name, size, _ = ctx.binlogs[-1]
    for position in (4, size):
        server_id = ctx.replica_id()
        run_dump(ctx, case, dump_label(name, position, 0, server_id),
                 com_binlog_dump(position, 0, server_id, name))
        count += 1
    # the empty name, as a replica sends it for "from the first binlog"
    server_id = ctx.replica_id()
    run_dump(ctx, case, dump_label(b"", 4, NON_BLOCKING, server_id),
             com_binlog_dump(4, NON_BLOCKING, server_id, b""))
    return {"dumps": count + 1}


def case_binlog_dump_errors(ctx: Context) -> dict:
    case = "binlog_dump_errors"
    end_only = ctx.pbs_gtid
    inputs = []
    first, first_size, first_events = ctx.binlogs[0]
    last, last_size, _ = ctx.binlogs[-1]
    for position in (0, 1, 2, 3, first_size + 1, first_size + 4096,
                     0x7FFFFFFF, 0xFFFFFFFF):
        inputs.append((first, position, NON_BLOCKING))
    if not end_only:
        largest = max(first_events, key=lambda event: event[2])
        for offset, _, size in (first_events[0], first_events[1],
                                first_events[2], largest):
            for delta in (1, size // 2, size - 1):
                inputs.append((first, offset + delta, NON_BLOCKING))
    inputs += [(last, last_size + 1, NON_BLOCKING), (last, last_size + 1, 0),
               (last, 0xFFFFFFFF, 0),
               (b"binlog.999999", 4, NON_BLOCKING),
               (b"binlog.999999", 4, 0),
               (b"nonexistent", 4, NON_BLOCKING),
               (b"", 0, NON_BLOCKING), (b"", 5, NON_BLOCKING)]
    for name, position, flags in inputs:
        server_id = ctx.replica_id()
        run_dump(ctx, case, dump_label(name, position, flags, server_id),
                 com_binlog_dump(position, flags, server_id, name),
                 end_only=end_only)
    return {"dumps": len(inputs), "compared": "end only" if end_only
            else "events and end"}


def case_binlog_dump_names(ctx: Context) -> dict:
    """Names a client may spell differently: MySQL keeps only the part
    after the last '/' and reads the name up to a NUL."""
    case = "binlog_dump_names"
    first = ctx.binlogs[0][0]
    names = [b"./" + first, b"/nonexistent/dir/" + first, first.upper(),
             first + b"\x00", first + b"\x00garbage", first + b" "]
    for name in names:
        server_id = ctx.replica_id()
        run_dump(ctx, case, dump_label(name, 4, NON_BLOCKING, server_id),
                 com_binlog_dump(4, NON_BLOCKING, server_id, name),
                 end_only=ctx.pbs_gtid)
    return {"dumps": len(names)}


def pbs_last_binlog(ctx: Context) -> "bytes | None":
    """The last binlog in PBS's storage when it names binlogs itself (GTID
    mode, rewrite): a position dump must name it there, not the source's."""
    if not ctx.pbs_gtid:
        return None
    index = Path(ctx.binsrv.storage) / "binlog.index"
    lines = [line for line in index.read_text().splitlines() if line]
    return Path(lines[-1]).name.encode()


def case_binlog_dump_flags(ctx: Context) -> dict:
    case = "binlog_dump_flags"
    end_only = ctx.pbs_gtid
    names = [ctx.binlogs[-1][0]] + ([] if end_only else [ctx.binlogs[0][0]])
    own = pbs_last_binlog(ctx)
    count = 0
    for name in names:
        for flags in (0x0, 0x1, 0x2, 0x3, 0x4, 0x8000, 0xFFFF):
            for server_id in (0, None):
                server_id = ctx.replica_id() if server_id is None else 0
                label = dump_label(name, 4, flags, server_id)
                if own is not None:
                    label += f" (PBS: {own.decode()})"
                run_dump(ctx, case, label,
                         com_binlog_dump(4, flags, server_id, name),
                         end_only=end_only,
                         pbs_payload=None if own is None else
                         com_binlog_dump(4, flags, server_id, own))
                count += 1
    return {"dumps": count}


def case_binlog_dump_checksum(ctx: Context) -> dict:
    case = "binlog_dump_checksum"
    name = ctx.binlogs[-1][0] if ctx.pbs_gtid else ctx.binlogs[0][0]
    own = pbs_last_binlog(ctx)
    count = 0
    for declare, label in ((CHECKSUM_NONE, "after checksum NONE"),
                           (None, "without a checksum declaration"),
                           (CHECKSUM_GLOBAL, "after @@global.binlog_checksum")):
        server_id = ctx.replica_id()
        run_dump(ctx, case, dump_label(name, 4, NON_BLOCKING, server_id) +
                 " " + label +
                 ("" if own is None else f" (PBS: {own.decode()})"),
                 com_binlog_dump(4, NON_BLOCKING, server_id, name),
                 checksum=declare != CHECKSUM_NONE and declare is not None,
                 declare=declare, end_only=ctx.pbs_gtid,
                 pbs_payload=None if own is None else
                 com_binlog_dump(4, NON_BLOCKING, server_id, own))
        count += 1
    return {"dumps": count}


def heartbeat_case(flags: int):
    def run(ctx: Context) -> dict:
        case = "heartbeat_v2" if flags & USE_HEARTBEAT_EVENT_V2 else \
            "heartbeat_v1"
        server_id = ctx.replica_id()
        if ctx.pbs_gtid:
            # other files: only the heartbeat types are comparable, and the
            # dump of everything stored ends where both sources idle
            # the empty GTID set: n_sids = 0 (8 bytes); no data at all is
            # malformed (MySQL: ER 1773)
            payload = com_binlog_dump_gtid(flags, server_id, b"", 4,
                                           b"\x00" * 8)
            label = (f"COM_BINLOG_DUMP_GTID of everything, flags {flags:#x}, "
                     f"heartbeat period {HEARTBEAT_PERIOD_NS} ns")
        else:
            name, size, _ = ctx.binlogs[-1]
            payload = com_binlog_dump(size, flags, server_id, name)
            label = (dump_label(name, size, flags, server_id) +
                     f", heartbeat period {HEARTBEAT_PERIOD_NS} ns")
        result = run_dump(ctx, case, label, payload,
                          heartbeat_ns=HEARTBEAT_PERIOD_NS,
                          structure=not ctx.pbs_gtid, seconds=2.5,
                          known=lambda key: PBT_048 if "HEARTBEAT" in key
                          and not flags & USE_HEARTBEAT_EVENT_V2 else
                          dump_ticket(key))
        types = {}
        for side in ("mysql", "pbs"):
            types[side] = sorted({event_name(event["type"])
                                  for event in result.get(side, {}).get(
                                      "events", [])
                                  if event["type"] in (HEARTBEAT,
                                                       HEARTBEAT_V2)})
        if ctx.pbs_gtid and types["mysql"] != types["pbs"]:
            ctx.record(case, f"heartbeat type: MySQL {types['mysql']}, PBS "
                       f"{types['pbs']}", "", label, True,
                       None if flags & USE_HEARTBEAT_EVENT_V2 else PBT_048, 0)
        return {"heartbeat_types": types}
    return run


def gtid_sets(ctx: Context) -> list:
    """(label, encoded set) of the generated GTID sets."""
    source = ctx.server_uuid
    top = ctx.max_gno
    uuid_bytes = uuid_module.UUID(source).bytes
    foreign = uuid_module.UUID(FOREIGN_UUID).bytes

    def encoded(*tsids):
        return commands.gtid_set([(sid, b"", intervals, None)
                                  for sid, intervals in tsids])
    sets = [("empty", b"\x00" * 8)]
    for upto in sorted({1, top // 2, top - 1, top}):
        if upto >= 1:
            sets.append((f"source:1-{upto}",
                         encoded((uuid_bytes, [(1, upto + 1)]))))
    sets += [
        (f"source:1-{top + 1} (one more than the source has)",
         encoded((uuid_bytes, [(1, top + 2)]))),
        (f"source:2-{top} (the first missing)",
         encoded((uuid_bytes, [(2, top + 1)]))),
        (f"source:1-3:5-{top} (a gap)",
         encoded((uuid_bytes, [(1, 4), (5, top + 1)]))),
        (f"source:{top}", encoded((uuid_bytes, [(top, top + 1)]))),
        ("foreign:1-10", encoded((foreign, [(1, 11)]))),
        (f"source:1-{top},foreign:1-5",
         encoded((uuid_bytes, [(1, top + 1)]), (foreign, [(1, 6)]))),
        ("source:tag1:1-3 (tagged format)",
         commands.gtid_set([(uuid_bytes, b"tag1", [(1, 4)], None)],
                           tagged=True)),
    ]
    return sets


def case_binlog_dump_gtid_sets(ctx: Context) -> dict:
    case = "binlog_dump_gtid_sets"
    count = 0
    for label, data in gtid_sets(ctx):
        for flags in (NON_BLOCKING, 0):
            server_id = ctx.replica_id()
            run_dump(ctx, case,
                     f"COM_BINLOG_DUMP_GTID '' : 4 flags {flags:#x} "
                     f"server_id {server_id} set {label}",
                     com_binlog_dump_gtid(flags, server_id, b"", 4, data),
                     structure=False,
                     known=lambda key: PBS_175 if ctx.args.source_gtid
                     else dump_ticket(key))
            count += 1
    return {"dumps": count, "source_gtids": ctx.source_gtids}


def case_replica_conversation(ctx: Context) -> dict:
    """The handshake of an 8.4 replica on one session (rpl_replica.cc
    get_master_version_and_clock(), get_master_uuid(), the semi-sync plugin
    without semi-sync, register_replica_on_source()), then its dump."""
    case = "replica_conversation"
    server_id = ctx.replica_id()
    steps = [com_query(statement) for statement in (
        b"SELECT UNIX_TIMESTAMP()", b"SELECT @@GLOBAL.SERVER_ID",
        HEARTBEAT_SET, CHECKSUM_GLOBAL, b"SELECT @source_binlog_checksum",
        b"SELECT @@GLOBAL.GTID_MODE", b"SELECT @@GLOBAL.SERVER_UUID",
        SLAVE_UUID)]
    steps.append(com_register_replica(server_id=server_id, user=b"",
                                      password=b"", port=3306,
                                      host=b""))
    if ctx.pbs_gtid or ctx.args.source_gtid:
        dump = com_binlog_dump_gtid(NON_BLOCKING, server_id, b"", 4,
                                    b"\x00" * 8)
    else:
        dump = com_binlog_dump(4, NON_BLOCKING, server_id, b"")

    def conversation(client):
        answers = [ask(client, step) for step in steps]
        answers.append(read_dump(client, dump))
        return answers
    now = time.time()
    mysql, pbs = ctx.both(conversation)
    if not isinstance(mysql, list) or not isinstance(pbs, list):
        ctx.record(case, "login failed", f"{mysql} {pbs}", "", True, None, 0)
        return {}
    for index, step in enumerate(steps):
        for key, detail, severity in statement_differences(
                step[1:], mysql[index], pbs[index], "replica", now):
            known = (PBS_175 if b"GTID_MODE" in step and ctx.args.source_gtid
                     else None)
            ctx.record(case, key, detail,
                       f"step {index + 1}: {step[:60]!r}", severity, known,
                       index)
    differences = compare_dumps(mysql[-1], pbs[-1], True,
                                structure=not ctx.pbs_gtid and
                                not ctx.args.source_gtid)
    for key, detail in differences:
        ctx.record(case, "dump: " + key, detail, repr(dump), True,
                   PBS_175 if ctx.args.source_gtid else None, 0)
    return {"steps": len(steps) + 1}


# ---------------------------------------------------------------------------
# other commands
# ---------------------------------------------------------------------------

def compare_command(ctx: Context, case: str, label: str, mysql: dict,
                    pbs: dict, sent_by_replicas: bool = True,
                    severity: "str | None" = None):
    """'severity' replaces the one compare_statement() gives (for the
    consequences of a command PBS does not support)."""
    for key, detail, found in statement_differences(
            b"", mysql, pbs,
            "replica" if sent_by_replicas else "near_miss", 0):
        ctx.record(case, key, detail, label, severity or found, None,
                   len(label))


def pbs_refuses_reset(ctx: Context) -> bool:
    answer = ctx.both(lambda client: ask(client,
                                         bytes([COM_RESET_CONNECTION])))[1]
    return answer["kind"] == "ERR"


def case_commands(ctx: Context) -> dict:
    case = "commands"
    server_id = ctx.replica_id()
    singles = {
        "COM_PING": bytes([COM_PING]),
        "COM_REGISTER_SLAVE": com_register_replica(server_id=server_id),
        "COM_REGISTER_SLAVE as a replica sends it (empty host, user and "
        "password)": com_register_replica(server_id=server_id, host=b"",
                                          user=b"", password=b""),
    }
    for label, payload in singles.items():
        mysql, pbs = ctx.both(lambda client, payload=payload:
                              ask(client, payload))
        compare_command(ctx, case, label, mysql, pbs)
    malformed = {
        "COM_REGISTER_SLAVE cut after the server_id":
            com_register_replica(server_id=server_id)[:5],
        "COM_REGISTER_SLAVE with no body": bytes([COM_REGISTER_SLAVE])}
    for label, payload in malformed.items():
        mysql, pbs = ctx.both(lambda client, payload=payload:
                              ask(client, payload))
        compare_command(ctx, case, label, mysql, pbs, sent_by_replicas=False)
    # no replica sends COM_RESET_CONNECTION (mysql_reset_connection())
    mysql, pbs = ctx.both(lambda client: ask(
        client, bytes([COM_RESET_CONNECTION])))
    compare_command(ctx, case, "COM_RESET_CONNECTION", mysql, pbs,
                    sent_by_replicas=False)

    def quit_conversation(client):
        client.send(frame(0, bytes([COM_QUIT])))
        return {"kind": commands.kind(commands.read_frame(client, 3.0))}
    mysql, pbs = ctx.both(quit_conversation)
    compare_command(ctx, case, "COM_QUIT", mysql, pbs)

    def reset_conversation(client):
        ask(client, com_query(CHECKSUM_ON))
        ask(client, bytes([COM_RESET_CONNECTION]))
        return ask(client, com_query(b"SELECT @source_binlog_checksum"))
    mysql, pbs = ctx.both(reset_conversation)
    # what follows from COM_RESET_CONNECTION being refused
    reset = UNSUPPORTED if pbs_refuses_reset(ctx) else None
    compare_command(ctx, case, "SELECT @source_binlog_checksum after the "
                    "checksum declaration and COM_RESET_CONNECTION",
                    mysql, pbs, severity=reset)

    def reset_then_dump(client):
        ask(client, com_query(CHECKSUM_ON))
        ask(client, bytes([COM_RESET_CONNECTION]))
        return read_dump(client, com_binlog_dump(4, NON_BLOCKING, server_id,
                                                 ctx.binlogs[-1][0]))["end"]
    mysql, pbs = ctx.both(reset_then_dump)
    compare_command(ctx, case, "COM_BINLOG_DUMP after the checksum "
                    "declaration and COM_RESET_CONNECTION", mysql, pbs,
                    severity=reset)

    def register_twice(client):
        ask(client, com_register_replica(server_id=server_id))
        return ask(client, com_register_replica(server_id=server_id))
    mysql, pbs = ctx.both(register_twice)
    compare_command(ctx, case, "COM_REGISTER_SLAVE twice", mysql, pbs)

    def query_after_ping(client):
        ask(client, bytes([COM_PING]))
        return ask(client, com_query(b"SELECT @@GLOBAL.SERVER_ID"))
    mysql, pbs = ctx.both(query_after_ping)
    compare_command(ctx, case, "SELECT @@GLOBAL.SERVER_ID after COM_PING",
                    mysql, pbs)
    return {"commands": len(singles) + len(malformed) + 6}


def case_command_bytes(ctx: Context) -> dict:
    """Every command byte alone. PBS knows a handful: "MySQL OK, PBS ERR"
    is 'unsupported'; ERR against ERR with other codes and a closed session
    against ERR are recorded, PBS OK against MySQL ERR is a problem."""
    case = "command_bytes"
    for byte in range(256):
        if byte in (COM_QUIT, 0x12, 0x1e):
            continue  # COM_QUIT and the dumps have cases of their own
        payload = bytes([byte])
        mysql, pbs = ctx.both(lambda client: ask(client, payload,
                                                 timeout=3.0))
        for key, detail, severity in statement_differences(
                b"", mysql, pbs, "near_miss", 0):
            ctx.record(case, key, detail, f"command byte {byte:#04x}",
                       severity, None, byte)
    return {"commands": 253}


def all_cases(ctx: Context) -> list:
    cases = [
        ("statements_replica", statements_case(STATEMENTS_REPLICA,
                                               "statements_replica")),
        ("statements_old_replica", statements_case(STATEMENTS_OLD_REPLICA,
                                                   "statements_old_replica")),
        ("statements_near_miss", statements_case(
            tagged(STATEMENTS_NEAR_MISS), "statements_near_miss")),
        ("statements_line_feed", statements_case(
            tagged(STATEMENTS_LINE_FEED), "statements_line_feed")),
        ("replica_conversation", case_replica_conversation)]
    if not ctx.pbs_gtid:
        cases.append(("binlog_dump_positions", case_binlog_dump_positions))
    cases += [
        ("binlog_dump_errors", case_binlog_dump_errors),
        ("binlog_dump_names", case_binlog_dump_names),
        ("binlog_dump_flags", case_binlog_dump_flags),
        ("binlog_dump_checksum", case_binlog_dump_checksum),
        ("heartbeat_v1", heartbeat_case(0)),
        ("heartbeat_v2", heartbeat_case(USE_HEARTBEAT_EVENT_V2))]
    if ctx.gtid_mode:
        cases.append(("binlog_dump_gtid_sets", case_binlog_dump_gtid_sets))
    cases += [("commands", case_commands),
              ("command_bytes", case_command_bytes)]
    if ctx.args.cases:
        patterns = [p for part in ctx.args.cases for p in part.split(",")]
        cases = [case for case in cases
                 if any(fnmatch.fnmatch(case[0], p) for p in patterns)]
    return cases


def run_case(ctx: Context, name: str, function) -> dict:
    result = {"case": name}
    if ctx.args.tls:
        result["tls"] = True
    if ctx.args.source_gtid:
        result["source_gtid"] = True
    problems = []
    try:
        result.update(function(ctx) or {})
    except (harness.Failure, OSError, ValueError,
            subprocess.SubprocessError) as failure:
        problems.append(harness.describe_failure(failure, 500))
    classes = ctx.case_classes(name)
    if classes:
        result["differences"] = classes
    failing = [entry for entry in classes if entry["severity"] == PROBLEM]
    if failing:
        result["known"] = sorted({entry["known"] for entry in failing})
        problems.append(f"{len(failing)} class(es) of differences: " +
                        "; ".join(entry["class"] for entry in failing))
    if ctx.pull.poll() is not None:
        problems.append("pull ended: " + ctx.binsrv.log_tail(6))
    result["ok"] = not problems
    if problems:
        result["why"] = "; ".join(problems)
    return result


def json_default(value):
    if isinstance(value, bytes):
        return value.hex()
    return str(value)


def main():
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    parser.add_argument("--mysql-basedir", type=Path, required=True)
    parser.add_argument("--binsrv", type=Path, required=True)
    parser.add_argument("--workdir", type=Path, required=True)
    parser.add_argument("--port", type=int, default=23900,
                        help="the source; pull listens on --port + 2")
    parser.add_argument("--mode", choices=["gtid", "position"],
                        default="position")
    parser.add_argument("--source-gtid", action="store_true",
                        help="with --mode position: the source runs with "
                             "GTID_MODE=ON")
    parser.add_argument("--tls", action="store_true",
                        help="every session logs in inside TLS on both "
                             "servers")
    parser.add_argument("--cases", action="append", metavar="GLOB[,GLOB]",
                        help="run the cases whose names match")
    parser.add_argument("--std-data", type=Path, default=listener.STD_DATA,
                        help="mtr/binlog_streaming/std_data of a checkout "
                             "(the RSA key and certificate of the listener)")
    args = parser.parse_args()
    std_data = args.std_data.expanduser()
    listener.AUTH_RSA_PRIVATE_KEY = std_data / "caching_sha2_rsa_priv.pem"
    listener.SSL = {"cert": str(std_data / "rs_cert.pem"),
                    "key": str(std_data / "rs_priv.pem")}
    if not listener.AUTH_RSA_PRIVATE_KEY.exists():
        parser.error(f"no {listener.AUTH_RSA_PRIVATE_KEY}: give --std-data")
    if args.source_gtid and args.mode != "position":
        parser.error("--source-gtid goes with --mode position")
    args.workdir = args.workdir.expanduser()
    args.workdir.mkdir(parents=True, exist_ok=True)
    gtid_source = args.mode == "gtid" or args.source_gtid
    harness.SERVER = harness.MySQLServer(args.mysql_basedir.expanduser(),
                                         args.workdir / "mysql", args.port,
                                         gtid_source, server_id=1)
    binsrv = harness.BINSRV = harness.BinlogServer(
        args.binsrv.expanduser(), args.workdir / "binsrv", args.port,
        args.mode == "gtid")
    ctx = Context(args, binsrv)
    results = []
    started = time.monotonic()
    signal.signal(signal.SIGTERM, lambda *_: sys.exit(143))
    harness.SERVER.start()
    try:
        server = harness.SERVER
        # the user of the raw client, with the password of listener_fuzz_
        # test.py, out of the binlogs
        server.sql(
            "SET sql_log_bin = 0; "
            f"CREATE USER IF NOT EXISTS '{listener.PULL_USER}'@'%' "
            "IDENTIFIED WITH caching_sha2_password BY "
            f"'{listener.PULL_PASSWORD}'; "
            "GRANT REPLICATION SLAVE, REPLICATION CLIENT ON *.* TO "
            f"'{listener.PULL_USER}'@'%';")
        machine = harness.FetchCrashMachine()
        machine.start_from_scratch()
        for index, workload in enumerate(WORKLOADS):
            if index:
                machine.flush_binary_logs()
            machine.run_workload(workload)
        binsrv.checkpoint_size = "1"
        # position mode: fetch_to_the_end() checks that every stored binlog
        # is the source's, byte for byte
        machine.fetch_to_the_end()
        ctx.server_id = int(server.sql("SELECT @@GLOBAL.server_id").strip())
        ctx.server_uuid = server.sql("SELECT @@GLOBAL.server_uuid").strip()
        ctx.source_gtids = server.sql(
            "SELECT @@GLOBAL.gtid_executed").strip().replace("\\n", "")
        ctx.max_gno = 0
        if ctx.source_gtids:
            ctx.max_gno = int(ctx.source_gtids.split(":")[-1].split("-")[-1])
        names = (server.binlog_names() if ctx.pbs_gtid
                 else binsrv.indexed_binlogs())
        for name in names:
            data = (server.binlog_as_sent(name) if ctx.pbs_gtid
                    else (binsrv.storage / name).read_bytes())
            ctx.binlogs.append((name.encode(), len(data),
                                harness.parse_events(data)))
        if not ctx.binlogs:
            raise harness.Failure("no binlogs")
        ctx.pull = start_pull(ctx)
        print(json.dumps({"setup": {
            "binlogs": [(name.decode(), size) for name, size, _ in
                        ctx.binlogs],
            "server_id": ctx.server_id, "server_uuid": ctx.server_uuid,
            "gtids": ctx.source_gtids}}), flush=True)
        for name, function in all_cases(ctx):
            result = run_case(ctx, name, function)
            print(json.dumps(result, default=json_default), flush=True)
            results.append(result)
    finally:
        if ctx.pull is not None:
            login.stop_pull(ctx.pull)
        harness.SERVER.stop()
    failures = [result for result in results if not result.get("ok")]
    print(json.dumps({"cases": len(results), "failures": len(failures),
                      "failed": [result["case"] for result in failures],
                      "mode": args.mode,
                      **({"tls": True} if args.tls else {}),
                      **({"source_gtid": True} if args.source_gtid else {}),
                      "seconds": round(time.monotonic() - started),
                      "passed": not failures}), flush=True)
    (args.workdir / "result.json").write_text(
        json.dumps(results, indent=2, default=json_default))
    return 1 if failures else 0


if __name__ == "__main__":
    sys.exit(main())
