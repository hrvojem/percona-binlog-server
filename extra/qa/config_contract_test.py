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

"""The configuration file against the README: the README is the oracle.

Earlier configuration checks were written from the code, so whatever the code
did was taken as right. Here every expectation comes from a README statement
(the case's JSON line names the README line), and a check that the README
still says it catches drift between the two.

Two commands load a configuration without a MySQL source:

- 'list': parses and validates the whole file, writes the instance_id,
  opens the storage (and the keyring) read-only; prints a JSON status.
- 'fetch' towards a closed port (--port): the same plus the logger (level,
  file) and the storage in streaming mode, then logs every setting and fails
  to connect. A configuration counts as accepted by fetch when fetch gets as
  far as the MySQL client library (or creates the storage metadata), and
  rejected when it stops before.

A case passes when both commands do what the README says ('list' only, for
the cases on the logger, which 'list' does not use); where the README says
nothing the outcome is recorded ('recorded_only') and the case passes.

Cases (one JSON line each; '<option>' is the dotted path, e.g.
'storage.checkpoint_size'):

  readme/...            the README itself: every documented option is in the
                        harness table and back, the sample config's keys are
                        documented, '(optional)' markers, enumerated values,
                        size and time suffix multipliers, the minimum
                        rewrite file size, every anchor sentence of the
                        table still present, every ```json block parses,
                        the 'list' output keys;
  sample/...            the README sample config and keyring and the repo's
                        main_config.json / keyring_data.json, paths
                        substituted (the storage becomes a local 'file'
                        one), must be accepted as they are;
  section/<s>/...       a section omitted, of a wrong JSON type, '{}', and
                        an unknown key in it ('unknown_key'); an unknown
                        top-level section ('section/unknown_key_top_level');
  <option>/...          per option: omitted, null, every wrong JSON type,
                        empty string, the key misspelled, the key moved to
                        another section (for an optional option these two
                        are 'unknown_key_misspelled' /
                        'unknown_key_wrong_section': the option silently
                        keeps its default), and by type: integer boundaries
                        (0, 1, max, max+1, -1, 1.5, 1.0, 1e2, 2^64), every
                        enumerated value and unknown / other-case ones,
                        every documented size and time suffix (with the
                        byte / second count fetch logs checked against the
                        README's multiplier), lower-case / two-letter /
                        fractional / signed / padded / overflowing units,
                        UUID shapes;
  rule/...              the README's cross-option rules: host+port or
                        dns_srv_name, gtid mode <-> rewrite section,
                        require_secure_transport <-> ssl, encryption needs
                        a keyring holding kek_id and a CTR cipher, backend
                        <-> URI scheme, absolute file URIs, keyring URI
                        scheme and file format, local_settings_path shapes,
                        logger file and level effects;
  json/...              the file as JSON: empty, not an object, comments,
                        trailing commas, duplicate keys, a byte order mark.

A failing case carries 'ticket': the known ticket it is filed as, or 'NEW'.

  python3 config_contract_test.py --binsrv ~/ws/build-merge-debug/binlog_server \\
    --workdir ~/ws/qa/config-contract [--readme ~/ws/merge-src/README.md] \\
    [--mode position|gtid] [--port 34200] [--cases 'storage.*' ...]
"""

import argparse
import copy
import fnmatch
import json
import os
import re
import shutil
import socket
import stat
import subprocess
import sys
from pathlib import Path

ACCEPT, REJECT = "accept", "reject"
OMIT = object()          # the key is left out
UINT16_MAX, UINT32_MAX = 65535, 4294967295
CANONICAL_UUID = re.compile(
    r"^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$")
SIZE_SHIFTS = {"K": 10, "M": 20, "G": 30, "T": 40, "P": 50}
TIME_MULTIPLIERS = {"s": 1, "m": 60, "h": 3600, "d": 86400}
GOOD_KEYRING = {"version": 1, "keys": [
    {"id": "alpha", "cipher": "AES-128-ECB",
     "data_hex": "00112233445566778899AABBCCDDEEFF"},
    {"id": "beta", "cipher": "AES-256-GCM",
     "data_hex": "00112233445566778899AABBCCDDEEFF"
                 "FFEEDDCCBBAA99887766554433221100"}]}
PBT030 = "Tomislav PBT-030"
PBT029 = "Tomislav PBT-029"
PBT036 = "Tomislav PBT-036"
PBS160 = "ticket 52 (PBS-160)"
PBS193 = "PBS-193"
DOC = "README (doc error)"

# ---------------------------------------------------------------------------
# the option table: one row per option the README documents. 'anchor' is
# text the README must contain (the row's README line is where it is found);
# 'kind' is the type the README gives (the sample config's JSON type, the
# documented values or unit syntax); 'presence' is required / optional /
# conditional (a cross-option rule in RULES decides); 'empty' and 'zero' are
# the expectations for "" and 0 where the README states one (None: the README
# says nothing, the outcome is recorded).
# ---------------------------------------------------------------------------

OPTIONS = [
    dict(key="instance.local_settings_path", kind="string",
         presence="required", empty=REJECT,
         anchor="a path to a writable local directory (which must already "
                "exist and be a directory"),
    dict(key="logger.level", kind="enum", presence="required",
         values=["trace", "debug", "info", "warning", "error", "fatal"],
         anchor="`<logger.level>` sets the minimum severity"),
    dict(key="logger.file", kind="string", presence="required", empty=ACCEPT,
         anchor="or an empty string `\"\"` meaning that all the output will "
                "be made to console"),
    dict(key="connection.host", kind="string", presence="conditional",
         anchor="`<connection.host>` - MySQL server host name"),
    dict(key="connection.port", kind="uint16", presence="conditional",
         anchor="`<connection.port>` - MySQL server port"),
    dict(key="connection.dns_srv_name", kind="string",
         presence="conditional",
         anchor="`<connection.dns_srv_name>` - the name of a DNS SRV record"),
    dict(key="connection.user", kind="string", presence="required",
         anchor="`<connection.user>` - the name of the MySQL user"),
    dict(key="connection.password", kind="string", presence="required",
         anchor="`<connection.password>` - the password for this MySQL user"),
    dict(key="connection.connect_timeout", kind="uint32",
         presence="required",
         anchor="`<connection.connect_timeout>` - the number of seconds"),
    dict(key="connection.read_timeout", kind="uint32", presence="required",
         anchor="`<connection.read_timeout>` - the number of seconds"),
    dict(key="connection.write_timeout", kind="uint32", presence="required",
         anchor="`<connection.write_timeout>` - the number of seconds"),
    dict(key="connection.ssl.mode", kind="enum", presence="required",
         values=["disabled", "preferred", "required", "verify_ca",
                 "verify_identity"],
         anchor="`<connection.ssl.mode>` - specifies the desired security "
                "state"),
    dict(key="connection.ssl.ca", kind="string", presence="optional",
         anchor="`<connection.ssl.ca>` (optional)"),
    dict(key="connection.ssl.capath", kind="string", presence="optional",
         anchor="`<connection.ssl.capath>` (optional)"),
    dict(key="connection.ssl.crl", kind="string", presence="optional",
         anchor="`<connection.ssl.crl>` (optional)"),
    dict(key="connection.ssl.crlpath", kind="string", presence="optional",
         anchor="`<connection.ssl.crlpath>` (optional)"),
    dict(key="connection.ssl.cert", kind="string", presence="optional",
         anchor="`<connection.ssl.cert>` (optional)"),
    dict(key="connection.ssl.key", kind="string", presence="optional",
         anchor="`<connection.ssl.key>` (optional)"),
    dict(key="connection.ssl.cipher", kind="string", presence="optional",
         anchor="`<connection.ssl.cipher>` (optional)"),
    # the README documents this one as '<connection.tls.ca>' (a doc error,
    # see readme/options_match_table); the anchor is the --tls-ciphersuites
    # sentence of that bullet
    dict(key="connection.tls.ciphersuites", kind="string",
         presence="optional",
         anchor="specifies the list of permissible TLSv1.3 cipher suites"),
    dict(key="connection.tls.version", kind="string", presence="optional",
         anchor="`<connection.tls.version>` (optional)"),
    dict(key="replication.server_id", kind="uint32", presence="required",
         anchor="`<replication.server_id>` - specifies the server ID"),
    dict(key="replication.idle_time", kind="uint32", presence="required",
         zero=ACCEPT,
         anchor="`<replication.idle_time>` - the number of seconds"),
    dict(key="replication.verify_checksum", kind="bool", presence="required",
         anchor="`<replication.verify_checksum>` - a boolean value"),
    dict(key="replication.mode", kind="enum", presence="required",
         values=["position", "gtid"],
         anchor="`<replication.mode>` - the replication mode, can be either"),
    dict(key="replication.rewrite.base_file_name", kind="string",
         presence="required", empty=REJECT, empty_ticket=PBT029,
         anchor="`<replication.rewrite.base_file_name>` - the base name"),
    dict(key="replication.rewrite.file_size", kind="size",
         presence="required", min=1024, zero=REJECT,
         anchor="The minimal allowed value of this parameter is `1024` "
                "bytes"),
    dict(key="replication_source.port", kind="uint16", presence="required",
         anchor="`<replication_source.port>` - the TCP port"),
    dict(key="replication_source.server_id", kind="uint32",
         presence="required",
         anchor="`<replication_source.server_id>` - the server ID the "
                "listener returns"),
    dict(key="replication_source.server_uuid", kind="uuid",
         presence="required", empty=REJECT,
         anchor="Must be in the canonical 8-4-4-4-12 lowercase hex form"),
    dict(key="replication_source.read_timeout", kind="uint32",
         presence="required",
         anchor="`<replication_source.read_timeout>` - the number of seconds"),
    dict(key="replication_source.write_timeout", kind="uint32",
         presence="required",
         anchor="`<replication_source.write_timeout>` - the number of "
                "seconds"),
    dict(key="replication_source.require_secure_transport", kind="bool",
         presence="required",
         anchor="`<replication_source.require_secure_transport>` - when "
                "`true`"),
    dict(key="replication_source.auth_rsa_private_key", kind="string",
         presence="optional",
         anchor="`<replication_source.auth_rsa_private_key>` (optional)"),
    dict(key="replication_source.ssl.cert", kind="string",
         presence="required", empty=REJECT,
         anchor="`<replication_source.ssl.cert>` - path to the PEM-encoded "
                "TLS certificate presented by the listener (must not be "
                "empty)"),
    dict(key="replication_source.ssl.key", kind="string", presence="required",
         empty=REJECT,
         anchor="`<replication_source.ssl.key>` - path to the PEM-encoded "
                "private key for the certificate (must not be empty)"),
    dict(key="replication_source.authentication.user", kind="string",
         presence="required", empty=REJECT,
         anchor="log in to the listener (must not be empty)"),
    dict(key="replication_source.authentication.password", kind="string",
         presence="required", empty=REJECT,
         anchor="the password associated with that account (must not be "
                "empty)"),
    dict(key="replication_source.authentication.plugin", kind="enum",
         presence="required", values=["caching_sha2_password"],
         anchor="Only `caching_sha2_password` is supported today; other "
                "values are rejected at configuration load time"),
    dict(key="keyring.uri", kind="string", presence="required",
         empty=REJECT,
         anchor="currently only 'file://' scheme is supported"),
    dict(key="storage.backend", kind="enum", presence="required",
         values=["file", "s3"],
         anchor="`<storage.backend>` - the type of the storage"),
    dict(key="storage.uri", kind="string", presence="required", empty=REJECT,
         anchor="`<storage.uri>` - specifies the location"),
    dict(key="storage.fs_buffer_directory", kind="string",
         presence="optional",
         anchor="`<storage.fs_buffer_directory>` (optional)"),
    dict(key="storage.checkpoint_size", kind="size", presence="optional",
         zero=ACCEPT,
         anchor="If not set or set to zero, checkpointing by size will be "
                "disabled"),
    dict(key="storage.checkpoint_interval", kind="time", presence="optional",
         zero=ACCEPT,
         anchor="If not set or set to zero, checkpointing by time interval "
                "will be disabled"),
    dict(key="storage.encryption.format", kind="enum", presence="required",
         values=["generic"],
         anchor="specifies the encryption format (currently only `generic` "
                "is supported)"),
    dict(key="storage.encryption.kek_id", kind="string", presence="required",
         empty=REJECT, anchor="This ID must be present in the keyring"),
    dict(key="storage.encryption.cipher", kind="string", presence="required",
         empty=REJECT,
         anchor="The cipher name specified here must be in `CTR` mode"),
    dict(key="telemetry.enabled", kind="bool", presence="optional",
         anchor="whether telemetry is produced (default `true`)"),
]
OPTION_BY_KEY = {row["key"]: row for row in OPTIONS}

# sections: (name, expectation when omitted, README anchor)
SECTIONS = [
    ("instance", REJECT, "This mandatory section identifies"),
    ("logger", REJECT, "#### \\<logger\\> section"),
    ("connection", REJECT, "#### \\<connection\\> section"),
    ("connection.ssl", ACCEPT, "#### \\<connection.ssl\\> optional section"),
    ("connection.tls", ACCEPT, "#### \\<connection.tls\\> optional section"),
    ("replication", REJECT, "#### \\<replication\\> section"),
    ("replication_source", REJECT, "#### \\<replication_source\\> section"),
    ("replication_source.authentication", REJECT,
     "#### \\<replication_source.authentication\\> section"),
    ("keyring", ACCEPT, "If this an optional section that specifies keyring"),
    ("storage", REJECT, "#### \\<storage\\> section"),
    ("storage.encryption", ACCEPT,
     "If this section is present, then all the binlog data files will be "
     "encrypted"),
    ("telemetry", ACCEPT, "When the section is omitted, telemetry is "
                          "enabled"),
]
# sections that exist only when a rule asks for them (tested under rule/)
CONDITIONAL_SECTIONS = {"replication.rewrite", "replication_source.ssl"}


# ---------------------------------------------------------------------------
# README parsing
# ---------------------------------------------------------------------------

class Readme:
    def __init__(self, path: Path):
        self.path = path
        self.text = path.read_text()
        self.lines = self.text.splitlines()
        self.blocks = []        # (first line number, language, text)
        language, start, body = None, 0, []
        for number, line in enumerate(self.lines, 1):
            if line.startswith("```"):
                if language is None:
                    language, start, body = line[3:].strip(), number + 1, []
                else:
                    self.blocks.append((start, language, "\n".join(body)))
                    language = None
            elif language is not None:
                body.append(line)
        first = self.find_line("### JSON Configuration file") or 1
        last = self.find_line("### Resuming previous operation") or len(
            self.lines)
        self.config_range = (first, last)
        self.bullets = {}       # key -> (line, optional, text)
        bullet = re.compile(r"^\s*- `<([a-z_]+(?:\.[a-z_]+)+)>`"
                            r"(\s*\(optional\))?")
        for number in range(first, last):
            line = self.lines[number - 1]
            match = bullet.match(line)
            if match and match[1] not in self.bullets:
                self.bullets[match[1]] = (number, bool(match[2]), line)
        self.sample = self.block_after(
            "configuration file has the following format")
        self.keyring_sample = self.block_after("##### Keyring file format")

    def find_line(self, text: str, start: int = 1) -> "int | None":
        for number in range(start, len(self.lines) + 1):
            if text in self.lines[number - 1]:
                return number
        return None

    def ref(self, text: str) -> str:
        number = self.find_line(text)
        return f"README.md:{number}" if number else "README.md:?"

    def block_after(self, text: str) -> "tuple[int, str] | None":
        number = self.find_line(text)
        if number is None:
            return None
        for start, language, body in self.blocks:
            if start > number:
                return start, body
        return None

    def bullet_text(self, key: str) -> str:
        """The bullet of 'key' with the indented lines under it."""
        if key not in self.bullets:
            return ""
        number = self.bullets[key][0]
        text = [self.lines[number - 1]]
        for line in self.lines[number:]:
            if line.startswith("  ") and line.strip().startswith("-"):
                text.append(line)
            else:
                break
        return "\n".join(text)

    def documented_values(self, key: str) -> "list | None":
        text = self.bullet_text(key)
        match = re.search(r"can be one of the ((?:`[^`]+`\s*/?\s*)+)", text)
        if match:
            return re.findall(r"`([^`]+)`", match[1])
        match = re.search(r"can be either `(\w+)`.*? or `(\w+)`", text)
        if match:
            return [match[1], match[2]]
        match = re.search(r"(?:currently only|Only) `(\w+)` is supported",
                          text)
        if match:
            return [match[1]]
        values = re.findall(r"^\s+- `(\w+)` - ", text, re.M)
        return values or None


def evaluate_product(expression: str) -> int:
    value = 1
    for factor in expression.replace(" ", "").split("*"):
        if "^" in factor:
            base, power = factor.split("^")
            value *= int(base) ** int(power)
        else:
            value *= int(factor)
    return value


# ---------------------------------------------------------------------------
# running binlog_server
# ---------------------------------------------------------------------------

class Runner:
    def __init__(self, args):
        self.args = args
        self.binsrv = args.binsrv
        self.counter = 0
        self.cases_dir = args.workdir / "cases"
        shutil.rmtree(self.cases_dir, ignore_errors=True)
        self.cases_dir.mkdir(parents=True)

    def new_case_dir(self) -> Path:
        self.counter += 1
        case_dir = self.cases_dir / f"{self.counter:04d}"
        (case_dir / "ls").mkdir(parents=True)
        (case_dir / "st").mkdir()
        (case_dir / "keyring.json").write_text(json.dumps(GOOD_KEYRING))
        return case_dir

    def run(self, verb: str, case_dir: Path, config_path: Path) -> dict:
        try:
            completed = subprocess.run(
                [str(self.binsrv), verb, str(config_path)],
                cwd=case_dir, capture_output=True, text=True, timeout=60,
                errors="replace",
                env=dict(os.environ, AWS_EC2_METADATA_DISABLED="true"))
            return {"rc": completed.returncode,
                    "out": completed.stdout + completed.stderr}
        except subprocess.TimeoutExpired as expired:
            out = expired.stdout or b""
            if isinstance(out, bytes):
                out = out.decode(errors="replace")
            return {"rc": None, "out": out}

    def load(self, case_dir: Path, config) -> dict:
        """'list' then 'fetch' on 'config' (a dict, or the file's text)."""
        config_path = case_dir / "config.json"
        if isinstance(config, (dict, list)):
            config_path.write_text(json.dumps(config, indent=2))
        elif isinstance(config, bytes):
            config_path.write_bytes(config)
        else:
            config_path.write_text(config)
        listed = self.run("list", case_dir, config_path)
        try:
            response = json.loads(listed["out"].strip().splitlines()[-1])
        except (ValueError, IndexError):
            response = {}
        list_ok = listed["rc"] == 0 and response.get("status") == "success"
        fetched = self.run("fetch", case_dir, config_path)
        log = fetched["out"]
        log_file = None
        if isinstance(config, dict):
            file_name = (config.get("logger") or {}).get("file") \
                if isinstance(config.get("logger"), dict) else None
            if isinstance(file_name, str) and file_name:
                log_file = Path(file_name)
                if not log_file.is_absolute():
                    log_file = case_dir / log_file
                if log_file.is_file():
                    log += log_file.read_text(errors="replace")
        storage_made = (case_dir / "st" / "metadata.json").exists()
        fetch_ok = ("mysql client version:" in log or
                    "initialized mysql client library" in log or
                    storage_made)
        errors = [line.split("] ", 2)[-1] for line in log.splitlines()
                  if "[  error]" in line or "[  fatal]" in line]
        errors = [line for line in errors if line not in (
            "unable to establish connection to mysql server",
            "fetching binlog events loop did not reach EOF")]
        return {"list": ACCEPT if list_ok else REJECT,
                "list_message": response.get("message",
                                             listed["out"][-300:]),
                "fetch": ACCEPT if fetch_ok else REJECT,
                "fetch_message": "; ".join(errors[-2:])[:300],
                "fetch_timed_out": fetched["rc"] is None,
                "log": log, "log_file": log_file, "stdout": fetched["out"]}


# ---------------------------------------------------------------------------
# configurations
# ---------------------------------------------------------------------------

def get_path(config: dict, key: str):
    node = config
    for part in key.split("."):
        if not isinstance(node, dict) or part not in node:
            return OMIT
        node = node[part]
    return node


def set_path(config: dict, key: str, value):
    parts = key.split(".")
    node = config
    for part in parts[:-1]:
        node = node.setdefault(part, {})
    if value is OMIT:
        node.pop(parts[-1], None)
    else:
        node[parts[-1]] = value


def needs_of(key: str) -> set:
    needs = set()
    for prefix, need in (("connection.ssl.", "conn_ssl"),
                         ("connection.tls.", "conn_tls"),
                         ("replication.rewrite.", "rewrite"),
                         ("replication_source.ssl.", "rs_ssl"),
                         ("keyring.", "keyring"),
                         ("storage.encryption.", "encryption"),
                         ("telemetry.", "telemetry")):
        if key.startswith(prefix) or key + "." == prefix:
            needs.add(need)
    if key in ("connection.dns_srv_name",):
        needs.add("dns")
    if key == "replication_source.require_secure_transport":
        # README: 'true' needs the ssl section, 'false' allows it
        needs.add("rs_ssl")
    return needs


GOOD_VALUES = {
    "connection.ssl.mode": "disabled",
    "connection.ssl.ca": "/nonexistent/ca.pem",
    "connection.ssl.capath": "/nonexistent/cadir",
    "connection.ssl.crl": "/nonexistent/crl.pem",
    "connection.ssl.crlpath": "/nonexistent/crldir",
    "connection.ssl.cert": "/nonexistent/client-cert.pem",
    "connection.ssl.key": "/nonexistent/client-key.pem",
    "connection.ssl.cipher": "ECDHE-RSA-AES128-GCM-SHA256",
    "connection.tls.ciphersuites": "TLS_AES_256_GCM_SHA384",
    "connection.tls.version": "TLSv1.3",
    "connection.dns_srv_name": "_mysql._tcp.pbs-qa.invalid",
    "replication_source.auth_rsa_private_key": "/nonexistent/rsa.pem",
    "telemetry.enabled": True,
}


def base_config(case_dir: Path, args, needs: "set | tuple" = ()) -> dict:
    needs = set(needs)
    config = {
        "instance": {"local_settings_path": str(case_dir / "ls")},
        "logger": {"level": "info", "file": ""},
        "connection": {"host": "127.0.0.1", "port": args.port,
                       "user": "rpl_user", "password": "rpl_password",
                       "connect_timeout": 2, "read_timeout": 2,
                       "write_timeout": 2},
        "replication": {"server_id": 42, "idle_time": 1,
                        "verify_checksum": True, "mode": args.mode},
        "replication_source": {
            "port": args.port + 1, "server_id": 142,
            "server_uuid": "00000000-0000-0000-0000-00000000008e",
            "read_timeout": 60, "write_timeout": 60,
            "require_secure_transport": False,
            "authentication": {"user": "rpl_user",
                               "password": "rpl_password",
                               "plugin": "caching_sha2_password"}},
        "storage": {"backend": "file", "uri": "file://" + str(
            case_dir / "st")},
    }
    if args.mode == "gtid" or "rewrite" in needs:
        config["replication"]["mode"] = "gtid"
        config["replication"]["rewrite"] = {"base_file_name": "binlog",
                                            "file_size": "128M"}
    if "conn_ssl" in needs:
        config["connection"]["ssl"] = {"mode": "disabled"}
    if "conn_tls" in needs:
        config["connection"]["tls"] = {"version": "TLSv1.3"}
    if "rs_ssl" in needs:
        config["replication_source"]["require_secure_transport"] = True
        config["replication_source"]["ssl"] = {
            "cert": "/nonexistent/source-cert.pem",
            "key": "/nonexistent/source-key.pem"}
    if "keyring" in needs or "encryption" in needs:
        config["keyring"] = {"uri": "file://" + str(case_dir /
                                                    "keyring.json")}
    if "encryption" in needs:
        config["storage"]["encryption"] = {
            "format": "generic", "kek_id": "alpha", "cipher": "AES-256-CTR"}
    if "telemetry" in needs:
        config["telemetry"] = {"enabled": True}
    if "dns" in needs:
        del config["connection"]["host"], config["connection"]["port"]
        config["connection"]["dns_srv_name"] = GOOD_VALUES[
            "connection.dns_srv_name"]
    return config


def option_base(case_dir: Path, args, key: str) -> dict:
    config = base_config(case_dir, args, needs_of(key))
    if get_path(config, key) is OMIT and key in GOOD_VALUES:
        set_path(config, key, GOOD_VALUES[key])
    return config


# ---------------------------------------------------------------------------
# effects checked in fetch's log
# ---------------------------------------------------------------------------

def logged_number(log: str, label: str) -> "int | None":
    """The value fetch logs for 'label': '<n><unit> (<count>)' or '<n>'."""
    match = re.search(re.escape(label) + r": (\d+)[A-Za-z_]?"
                      r"(?: \((\d+)s?\))?", log)
    if not match:
        return None
    return int(match[2] if match[2] else match[1])


def expect_logged(label: str, value: int):
    def check(outcome, case_dir):
        logged = logged_number(outcome["log"], label)
        if logged != value:
            return f"fetch logs {label} = {logged}, the README says {value}"
        return None
    return check


def expect_not_logged(label: str):
    def check(outcome, case_dir):
        if label + ":" in outcome["log"]:
            return f"fetch logs '{label}' though the option is not set"
        return None
    return check


SEVERITIES = ["trace", "debug", "info", "warning", "error", "fatal"]


def expect_level(level: str):
    def check(outcome, case_dir):
        floor = SEVERITIES.index(level)
        below = set()
        for line in outcome["log"].splitlines():
            match = re.match(r"^\[[^\]]+\] \[\s*(\w+)\]", line)
            if match and match[1] in SEVERITIES and \
                    SEVERITIES.index(match[1]) < floor:
                below.add(match[1])
        if below:
            return (f"level '{level}' still logs " + ", ".join(sorted(below)))
        if level == "info" and "[   info]" not in outcome["log"]:
            return "level 'info' logs no info line"
        return None
    return check


def expect_console_log(outcome, case_dir):
    if "[   info]" not in outcome["stdout"]:
        return "logger.file \"\" but no info line on the console"
    return None


def expect_file_log(outcome, case_dir):
    log_file = case_dir / "binsrv.log"
    if not log_file.is_file() or "[   info]" not in log_file.read_text():
        return "logger.file set but the file has no info line"
    if "[   info]" in outcome["stdout"]:
        return "logger.file set but info lines still go to the console"
    return None


def expect_instance_id(outcome, case_dir):
    id_file = case_dir / "ls" / "instance_id"
    if not id_file.is_file():
        return "no instance_id file in local_settings_path"
    if not CANONICAL_UUID.match(id_file.read_text().strip()):
        return f"instance_id is not a canonical UUID: " \
               f"{id_file.read_text()[:60]!r}"
    return None


def expect_storage_used(outcome, case_dir):
    if not (case_dir / "st" / "metadata.json").is_file():
        return "fetch did not create the storage in storage.uri"
    return None


def expect_keyring_loaded(outcome, case_dir):
    if "storage keyring status: keyring is not initialized" in \
            outcome["log"]:
        return "keyring configured but fetch reports it not initialized"
    return None


# ---------------------------------------------------------------------------
# cases
# ---------------------------------------------------------------------------

class Case:
    def __init__(self, name, expect, build, readme="", effect=None,
                 ticket=None, list_only=False, fetch_only=False, note="",
                 rejection=None):
        self.name = name
        self.expect = expect        # ACCEPT, REJECT or None (record)
        self.build = build          # case_dir -> config (dict / str / bytes)
        self.readme = readme
        self.effect = effect        # (outcome, case_dir) -> problem or None
        self.ticket = ticket        # the known ticket if this case fails
        self.list_only = list_only  # fetch does more (logger): list decides
        self.fetch_only = fetch_only  # list does not use it: fetch decides
        self.note = note
        self.rejection = rejection  # message -> problem or None (REJECT)


def names_value(value: str):
    """A refusal must name the value that was refused, so that a mistyped
    value can be found (PBS-193: an unknown cipher is reported as 'only CTR
    mode is supported')."""
    def check(message):
        if value.lower() not in message.lower():
            return f"the error does not name '{value}': {message[:160]}"
        return None
    return check


def misspelled(name: str) -> str:
    if "_" in name:
        return name.replace("_", "-", 1)
    return name + "s" if not name.endswith("s") else name[:-1]


def wrong_section_of(key: str) -> str:
    parts = key.split(".")
    if len(parts) >= 3:
        return ".".join(parts[:-2] + [parts[-1]])      # one level up
    other = "replication" if parts[0] == "storage" else "storage"
    return other + "." + parts[-1]


def wrong_types(kind: str) -> list:
    """(class, value) of every JSON type the README's type is not."""
    string = ("type_string", "1")
    number = ("type_number", 1)
    boolean = ("type_bool", True)
    obj = ("type_object", {})
    array = ("type_array", [])
    if kind in ("uint16", "uint32"):
        return [string, boolean, obj, array]
    if kind == "bool":
        return [("type_string", "true"), ("type_number", 1), obj, array]
    if kind == "size":
        return [("type_number", 1048576), boolean, obj, array]
    if kind == "time":
        return [("type_number", 30), boolean, obj, array]
    return [number, boolean, obj, array]


def option_cases(row: dict, args, readme: Readme) -> list:
    key, kind = row["key"], row["kind"]
    ref = readme.ref(row["anchor"])
    cases = []
    logger_option = key.startswith("logger.")

    def value_case(cls, value, expect, effect=None, ticket=None, note="",
                   mutate=None):
        def build(case_dir, value=value, mutate=mutate):
            config = option_base(case_dir, args, key)
            set_path(config, key, value)
            if mutate:
                mutate(config, case_dir)
            return config
        cases.append(Case(f"{key}/{cls}", expect, build, ref, effect,
                          ticket, list_only=False, fetch_only=logger_option,
                          note=note))

    # omitted / null
    if row["presence"] == "required":
        value_case("omitted", OMIT, REJECT)
        value_case("null", None, REJECT)
    elif row["presence"] == "optional":
        effect = None
        if key == "storage.checkpoint_size":
            effect = expect_not_logged(
                "binlog storage backend checkpointing size")
        if key == "storage.checkpoint_interval":
            effect = expect_not_logged(
                "binlog storage backend checkpointing interval")
        value_case("omitted", OMIT, ACCEPT, effect,
                   note="README marks it optional")
        value_case("null", None, None, note="README: optional; null is "
                                            "not described")
    # wrong JSON types
    for cls, value in wrong_types(kind):
        value_case(cls, value, REJECT, note="README type: " + kind)
    # misspelled key / key in another section
    good = option_base(Path("/x"), args, key)
    good_value = get_path(good, key)
    name = key.split(".")[-1]
    typo = misspelled(name)
    parent = key.rsplit(".", 1)[0]

    def typo_build(case_dir):
        config = option_base(case_dir, args, key)
        value = get_path(config, key)
        set_path(config, key, OMIT)
        set_path(config, parent + "." + typo, value)
        return config
    # an optional option under another name is an unknown key that leaves
    # the option at its default (Tomislav PBT-030); a required one is
    # missing, which is rejected
    prefix = "unknown_key_" if row["presence"] == "optional" else ""
    cases.append(Case(f"{key}/{prefix}misspelled", REJECT, typo_build, ref,
                      ticket=PBT030, fetch_only=logger_option,
                      note=f"'{typo}' instead of '{name}'"))
    moved = wrong_section_of(key)

    def moved_build(case_dir):
        config = option_base(case_dir, args, key)
        value = get_path(config, key)
        set_path(config, key, OMIT)
        set_path(config, moved, value)
        return config
    cases.append(Case(f"{key}/{prefix}wrong_section", REJECT, moved_build,
                      ref,
                      ticket=PBT030, fetch_only=logger_option,
                      note=f"moved to '{moved}'"))
    # empty string
    if kind in ("string", "enum", "size", "time", "uuid"):
        expect = row.get("empty")
        if kind in ("enum", "size", "time"):
            expect = REJECT
        if kind == "time" and row.get("presence") == "optional":
            expect = REJECT
        value_case("empty_string", "", expect,
                   ticket=row.get("empty_ticket"))
    # by kind
    if kind in ("uint16", "uint32"):
        top = UINT16_MAX if kind == "uint16" else UINT32_MAX
        value_case("zero", 0, row.get("zero"),
                   note="the README gives no lower bound")
        value_case("one", 1, ACCEPT)
        value_case("max", top, ACCEPT)
        value_case("max_plus_1", top + 1, REJECT)
        value_case("negative", -1, REJECT)
        value_case("fraction", 1.5, REJECT)
        value_case("integral_float", 1.0, None)
        value_case("exponent", 1e2, None)
        value_case("two_to_64", 2 ** 64, REJECT)
        if key.endswith("timeout") or key.endswith("server_id") or \
                key.endswith("idle_time"):
            label = {
                "connection.connect_timeout":
                    "mysql connect timeout (seconds)",
                "connection.read_timeout": "mysql read timeout (seconds)",
                "connection.write_timeout": "mysql write timeout (seconds)",
                "replication.server_id": "mysql replication server id",
                "replication.idle_time":
                    "mysql replication idle time (seconds)"}.get(key)
            if label:
                value_case("value_used", 7, ACCEPT,
                           expect_logged(label, 7))
    elif kind == "bool":
        value_case("true", True, ACCEPT)
        value_case("false", False, ACCEPT)
    elif kind == "enum":
        for value in row["values"]:
            effect = expect_level(value) if key == "logger.level" else None

            def mutate(config, case_dir, value=value):
                if key == "replication.mode":
                    if value == "gtid":
                        config["replication"]["rewrite"] = {
                            "base_file_name": "binlog", "file_size": "128M"}
                    else:
                        config["replication"].pop("rewrite", None)
                if key == "storage.backend" and value == "s3":
                    config["storage"]["uri"] = (
                        f"http://key:secret@127.0.0.1:{args.port + 2}"
                        "/bucket/vault")
            expect = ACCEPT
            note = ""
            if key == "storage.backend" and value == "s3":
                # 'list' opens the bucket: nothing listens there
                expect, note = None, "no S3 server: the outcome is recorded"
            value_case("value_" + value, value, expect, effect, note=note,
                       mutate=mutate)
        value_case("unknown", "bogus", REJECT)
        value_case("upper_case", row["values"][0].upper(), None,
                   note="the README lists lower-case values only")
        value_case("padded", " " + row["values"][0], None)
    elif kind == "size":
        label = ("binlog storage backend checkpointing size"
                 if key == "storage.checkpoint_size"
                 else "rewrite binlog file size")
        for suffix, shift in SIZE_SHIFTS.items():
            value_case("suffix_" + suffix, "3" + suffix, ACCEPT,
                       expect_logged(label, 3 << shift))
        value_case("no_suffix", "4096", ACCEPT, expect_logged(label, 4096))
        value_case("zero", "0", row.get("zero"))
        if "min" in row:
            value_case("min", str(row["min"]), ACCEPT)
            value_case("min_minus_1", str(row["min"] - 1), REJECT)
            value_case("one_k", "1K", ACCEPT)
        value_case("suffix_lower_k", "3k", REJECT,
                   note="README: /\\d+[KMGTP]?/")
        value_case("suffix_two_letters", "3KB", REJECT)
        value_case("suffix_bytes", "3B", REJECT)
        value_case("fraction", "1.5K", REJECT)
        value_case("negative", "-1", REJECT)
        value_case("plus_sign", "+3", REJECT)
        value_case("space_before_suffix", "3 K", REJECT)
        value_case("leading_space", " 3K", REJECT)
        value_case("hex", "0x400", REJECT)
        value_case("largest", "16383P", ACCEPT,
                   expect_logged(label, 16383 << 50))
        value_case("overflow", "16384P", REJECT,
                   note="2^64 bytes cannot be represented")
        value_case("overflow_digits", "18446744073709551616", REJECT)
    elif kind == "time":
        label = "binlog storage backend checkpointing interval"
        for suffix, multiplier in TIME_MULTIPLIERS.items():
            value_case("suffix_" + suffix, "3" + suffix, ACCEPT,
                       expect_logged(label, 3 * multiplier))
        value_case("no_suffix", "45", ACCEPT, expect_logged(label, 45))
        value_case("zero", "0", row.get("zero"))
        value_case("suffix_upper_s", "3S", REJECT,
                   note="README: /\\d+[smhd]?/")
        value_case("suffix_week", "3w", REJECT)
        value_case("suffix_ms", "3ms", REJECT)
        value_case("fraction", "1.5h", REJECT)
        value_case("negative", "-1", REJECT)
        value_case("space_before_suffix", "3 s", REJECT)
        value_case("largest", "213503982334601d", None,
                   note="fits 64 bits of seconds; its use at run time "
                        "overflows (Tomislav PBT-028)")
        value_case("overflow", "213503982334602d", REJECT,
                   note="more than 2^64 seconds")
    elif kind == "uuid":
        value_case("canonical", "aaaaaaaa-bbbb-4ccc-8ddd-eeeeeeeeeeee",
                   ACCEPT)
        value_case("nil", "00000000-0000-0000-0000-000000000000", ACCEPT)
        value_case("upper_case", "AAAAAAAA-BBBB-4CCC-8DDD-EEEEEEEEEEEE",
                   REJECT, ticket=PBT036,
                   note="README: canonical lowercase hex form")
        value_case("no_dashes", "aaaaaaaabbbb4ccc8dddeeeeeeeeeeee", REJECT)
        value_case("braces", "{aaaaaaaa-bbbb-4ccc-8ddd-eeeeeeeeeeee}",
                   REJECT)
        value_case("short", "aaaaaaaa-bbbb-4ccc-8ddd-eeeeeeeeeee", REJECT)
        value_case("non_hex", "gaaaaaaa-bbbb-4ccc-8ddd-eeeeeeeeeeee",
                   REJECT)
        value_case("padded", " aaaaaaaa-bbbb-4ccc-8ddd-eeeeeeeeeeee",
                   REJECT)
    if kind == "string" and row.get("empty") == REJECT:
        value_case("whitespace", " ", None)
    if key == "replication.rewrite.base_file_name":
        value_case("slash", "dir/binlog", REJECT, ticket=PBT029,
                   note="a binlog file name, not a path (README: E.g. "
                        "`rewritten_binlog`)")
        value_case("dot_dot", "..", REJECT, ticket=PBT029)
    return cases


def section_cases(args, readme: Readme) -> list:
    cases = []
    for name, omit_expect, anchor in SECTIONS:
        ref = readme.ref(anchor)
        needs = needs_of(name + ".x")
        list_only = False

        def build_with(value, name=name, needs=needs):
            def build(case_dir):
                config = base_config(case_dir, args, needs)
                set_path(config, name, value)
                return config
            return build
        cases.append(Case(f"section/{name}/omitted", omit_expect,
                          build_with(OMIT), ref))
        cases.append(Case(f"section/{name}/type_array", REJECT,
                          build_with([]), ref))
        cases.append(Case(f"section/{name}/type_string", REJECT,
                          build_with("yes"), ref))
        cases.append(Case(f"section/{name}/null", omit_expect if
                          omit_expect == REJECT else None,
                          build_with(None), ref))
        # '{}' is valid only when the section has no required key
        required = [row for row in OPTIONS if row["key"].rsplit(
            ".", 1)[0] == name and row["presence"] == "required"]
        cases.append(Case(f"section/{name}/empty_object",
                          REJECT if required else ACCEPT, build_with({}),
                          ref))

        def unknown_key(case_dir, name=name, needs=needs):
            config = base_config(case_dir, args, needs)
            if get_path(config, name) is OMIT:
                set_path(config, name, {})
                if name == "connection.ssl":
                    config["connection"]["ssl"] = {"mode": "disabled"}
            get_path(config, name)["bogus_option"] = 1
            return config
        cases.append(Case(f"section/{name}/unknown_key", REJECT,
                          unknown_key, ref, ticket=PBT030,
                          list_only=list_only))

    def unknown_section(case_dir):
        config = base_config(case_dir, args)
        config["telemetri"] = {"enabled": False}
        return config
    cases.append(Case("section/unknown_key_top_level", REJECT,
                      unknown_section,
                      readme.ref("### JSON Configuration file"),
                      ticket=PBT030,
                      note="'telemetri': a misspelled section"))
    return cases


def rule_cases(args, readme: Readme) -> list:
    cases = []

    def add(name, expect, mutate, anchor, needs=(), effect=None,
            ticket=None, fetch_only=False, note="", rejection=None):
        def build(case_dir):
            config = base_config(case_dir, args, needs)
            mutate(config, case_dir)
            return config
        cases.append(Case("rule/" + name, expect, build, readme.ref(anchor),
                          effect, ticket, fetch_only=fetch_only, note=note,
                          rejection=rejection))

    conn = "you should specify either `<connection.host>` / " \
           "`<connection.port>` pair or single `<connection.dns_srv_name>`"
    dns = GOOD_VALUES["connection.dns_srv_name"]
    add("connection/host_without_port", REJECT,
        lambda c, d: c["connection"].pop("port"), conn)
    add("connection/port_without_host", REJECT,
        lambda c, d: c["connection"].pop("host"), conn)
    add("connection/neither", REJECT,
        lambda c, d: [c["connection"].pop("host"),
                      c["connection"].pop("port")], conn)
    add("connection/dns_and_host_port", REJECT,
        lambda c, d: c["connection"].update(dns_srv_name=dns), conn)
    add("connection/dns_and_host", REJECT,
        lambda c, d: [c["connection"].pop("port"),
                      c["connection"].update(dns_srv_name=dns)],
        conn)
    add("connection/dns_only", ACCEPT, lambda c, d: None, conn,
        needs=("dns",))

    gtid = "`gtid` mode requires the `<replication.rewrite>` section"
    absent = "must be absent when it is set to `position`"

    def gtid_without_rewrite(c, d):
        c["replication"]["mode"] = "gtid"
        c["replication"].pop("rewrite", None)
    add("replication/gtid_without_rewrite", REJECT, gtid_without_rewrite,
        gtid)

    def position_with_rewrite(c, d):
        c["replication"]["mode"] = "position"
        c["replication"]["rewrite"] = {"base_file_name": "binlog",
                                       "file_size": "128M"}
    add("replication/position_with_rewrite", REJECT, position_with_rewrite,
        absent)
    add("replication/rewrite_used", ACCEPT, lambda c, d: None,
        "change to a new binary log file when the size", needs=("rewrite",),
        effect=expect_logged("rewrite binlog file size", 128 << 20))

    secure = "when `true`, the listener requires secure transport and " \
             "`<replication_source.ssl>` must be present"

    def secure_without_ssl(c, d):
        c["replication_source"]["require_secure_transport"] = True
        c["replication_source"].pop("ssl", None)
    add("replication_source/secure_without_ssl", REJECT, secure_without_ssl,
        secure)

    def insecure_with_ssl(c, d):
        c["replication_source"]["require_secure_transport"] = False
    add("replication_source/insecure_with_ssl", ACCEPT, insecure_with_ssl,
        "When `false`, the SSL section is not required", needs=("rs_ssl",))
    add("replication_source/insecure_without_ssl", ACCEPT,
        lambda c, d: None, "When `false`, the SSL section is not required")

    def rsa_empty(c, d):
        c["replication_source"]["auth_rsa_private_key"] = ""
    add("replication_source/rsa_key_empty_insecure", None, rsa_empty,
        "`<replication_source.auth_rsa_private_key>` (optional)",
        note="the README does not say what an empty path means")
    add("replication_source/rsa_key_empty_secure", None, rsa_empty,
        "`<replication_source.auth_rsa_private_key>` (optional)",
        needs=("rs_ssl",),
        note="the README does not say what an empty path means")

    keyring_needed = "It must be present if the storage has at least one " \
                     "encrypted binlog file"

    def encryption_without_keyring(c, d):
        c.pop("keyring")
    add("encryption/without_keyring", REJECT, encryption_without_keyring,
        keyring_needed, needs=("encryption",))
    add("encryption/kek_not_in_keyring", REJECT,
        lambda c, d: c["storage"]["encryption"].update(kek_id="gamma"),
        "This ID must be present in the keyring", needs=("encryption",))
    add("encryption/kek_id_other_case", REJECT,
        lambda c, d: c["storage"]["encryption"].update(kek_id="ALPHA"),
        "This ID must be present in the keyring", needs=("encryption",),
        note="keyring ids are strings; 'ALPHA' is not 'alpha'")
    add("encryption/used", ACCEPT, lambda c, d: None,
        "If this section is present, then all the binlog data files will "
        "be encrypted", needs=("encryption",), effect=expect_keyring_loaded)
    ctr = "The cipher name specified here must be in `CTR` mode"
    for cipher in ("AES-256-CBC", "AES-256-GCM", "AES-256-ECB"):
        add("encryption/cipher_" + cipher.split("-")[-1].lower(), REJECT,
            lambda c, d, cipher=cipher: c["storage"]["encryption"].update(
                cipher=cipher), ctr, needs=("encryption",))
    for cipher in ("AES-128-CTR", "AES-192-CTR", "ARIA-256-CTR",
                   "CAMELLIA-128-CTR"):
        expect = ACCEPT
        note = ""
        if cipher == "AES-192-CTR":
            # alpha is AES-128-ECB: README says this pair is not supported
            expect, note = None, ("README: 'not OK to be XXX-192-CTR' with "
                                  "an ECB KEK; when it is refused is not "
                                  "said")
        add("encryption/cipher_" + cipher.lower(), expect,
            lambda c, d, cipher=cipher: c["storage"]["encryption"].update(
                cipher=cipher), ctr, needs=("encryption",), note=note)
    for label, cipher in (("unknown", "FOO-256-CTR"),
                          ("misspelled", "AREA-128-CTR")):
        add(f"encryption/cipher_{label}", REJECT,
            lambda c, d, cipher=cipher: c["storage"]["encryption"].update(
                cipher=cipher), ctr, needs=("encryption",),
            ticket=PBS193, rejection=names_value(cipher),
            note="a CTR-mode name OpenSSL does not know: the error must "
                 "name it, not say that only CTR mode is supported")
    add("encryption/cipher_lower_case", None,
        lambda c, d: c["storage"]["encryption"].update(cipher="aes-256-ctr"),
        ctr, needs=("encryption",),
        note="the README writes cipher names in upper case only")

    scheme = "When `<storage.backend>` is set to `file`, `<storage.uri>` " \
             "must be `file://...`"
    add("storage/file_backend_s3_uri", REJECT,
        lambda c, d: c["storage"].update(uri="s3://bucket/vault"), scheme)
    add("storage/file_backend_http_uri", REJECT,
        lambda c, d: c["storage"].update(
            uri=f"http://127.0.0.1:{args.port + 2}/bucket/vault"), scheme)
    add("storage/s3_backend_file_uri", REJECT,
        lambda c, d: c["storage"].update(backend="s3"),
        "When `<storage.backend>` is set to `s3`, `<storage.uri>` can be "
        "either")
    add("storage/file_uri_relative", REJECT,
        lambda c, d: c["storage"].update(uri="file://relative/vault"),
        "Relative paths are not supported")
    add("storage/file_uri_no_scheme", REJECT,
        lambda c, d: c["storage"].update(uri=str(d / "st")), scheme)
    add("storage/file_uri_used", ACCEPT, lambda c, d: None,
        "`file://<local_fs_path>`, where `<local_fs_path>` is an absolute "
        "path", effect=expect_storage_used)
    add("storage/file_uri_missing_directory", None,
        lambda c, d: c["storage"].update(uri="file://" + str(d / "nope")),
        "`file://<local_fs_path>`, where `<local_fs_path>` is an absolute "
        "path", note="the README does not say whether it is created")

    keyring_uri = "currently only 'file://' scheme is supported"
    add("keyring/uri_http", REJECT,
        lambda c, d: c["keyring"].update(uri="http://127.0.0.1/k.json"),
        keyring_uri, needs=("keyring",))
    add("keyring/uri_missing_file", REJECT,
        lambda c, d: c["keyring"].update(uri="file://" + str(d / "no.json")),
        keyring_uri, needs=("keyring",))
    add("keyring/uri_plain_path", REJECT,
        lambda c, d: c["keyring"].update(uri=str(d / "keyring.json")),
        keyring_uri, needs=("keyring",))
    add("keyring/used", ACCEPT, lambda c, d: None, keyring_uri,
        needs=("keyring",), effect=expect_keyring_loaded)

    def keyring_file(content):
        def mutate(c, d):
            (d / "keyring.json").write_text(
                content if isinstance(content, str) else json.dumps(content))
        return mutate
    version_anchor = "`version` - currently should always be equal to `1`"
    bad_version = dict(GOOD_KEYRING, version=2)
    add("keyring/file_version_2", REJECT, keyring_file(bad_version),
        version_anchor, needs=("keyring",))
    short = copy.deepcopy(GOOD_KEYRING)
    short["keys"][1]["data_hex"] = short["keys"][1]["data_hex"][:-2]
    add("keyring/file_key_length_mismatch", REJECT, keyring_file(short),
        "make sure that the key size identified from the cipher name "
        "matches the actual `data_hex` length", needs=("keyring",))
    duplicate = copy.deepcopy(GOOD_KEYRING)
    duplicate["keys"][1]["id"] = "alpha"
    add("keyring/file_duplicate_id", REJECT, keyring_file(duplicate),
        "`id` - a unique string identifier", needs=("keyring",))
    other_mode = copy.deepcopy(GOOD_KEYRING)
    other_mode["keys"][0]["cipher"] = "AES-128-OFB"
    add("keyring/file_mode_ofb", REJECT, keyring_file(other_mode),
        "Make sure that the mode of the `cipher` is one of the `ECB`, `CBC`, "
        "`CTR`, or `GCM`", needs=("keyring",))
    add("keyring/file_not_json", REJECT, keyring_file("not json"),
        "Keyring JSON file should represent a top-level JSON object",
        needs=("keyring",))
    for mode, data_hex in (("CBC", "00112233445566778899AABBCCDDEEFF"),
                           ("CTR", "00112233445566778899AABBCCDDEEFF")):
        good_mode = copy.deepcopy(GOOD_KEYRING)
        good_mode["keys"][0]["cipher"] = "AES-128-" + mode
        good_mode["keys"][0]["data_hex"] = data_hex
        add("keyring/file_mode_" + mode.lower(), ACCEPT,
            keyring_file(good_mode),
            "Make sure that the mode of the `cipher` is one of the `ECB`, "
            "`CBC`, `CTR`, or `GCM`", needs=("encryption",))

    lsp = "a path to a writable local directory (which must already exist " \
          "and be a directory, or a symbolic link to one)"

    def lsp_to(target):
        def mutate(c, d):
            c["instance"]["local_settings_path"] = str(target(d))
        return mutate

    def regular_file(d):
        (d / "a_file").write_text("x")
        return d / "a_file"

    def symlink_dir(d):
        (d / "link").symlink_to(d / "ls")
        return d / "link"

    def dangling(d):
        (d / "dangling").symlink_to(d / "nowhere")
        return d / "dangling"

    def read_only(d):
        (d / "ro").mkdir()
        (d / "ro").chmod(0o555)
        return d / "ro"
    add("local_settings_path/missing", REJECT,
        lsp_to(lambda d: d / "nowhere"), lsp)
    add("local_settings_path/regular_file", REJECT, lsp_to(regular_file),
        lsp)
    add("local_settings_path/symlink_to_directory", ACCEPT,
        lsp_to(symlink_dir), lsp)
    add("local_settings_path/dangling_symlink", REJECT, lsp_to(dangling),
        lsp)
    if os.geteuid() != 0:
        add("local_settings_path/read_only", REJECT, lsp_to(read_only),
            lsp, note="README: a writable directory; no instance_id yet")
    add("local_settings_path/relative", None,
        lsp_to(lambda d: Path("ls")), lsp,
        note="the README does not say relative to what")
    add("local_settings_path/instance_id_created", ACCEPT,
        lambda c, d: None,
        "the utility generates a stable instance identifier and stores it "
        "in an `instance_id` file", effect=expect_instance_id)

    def malformed_id(c, d):
        (d / "ls" / "instance_id").write_text("not-a-uuid\n")
    add("local_settings_path/malformed_instance_id", ACCEPT, malformed_id,
        "a missing or malformed `instance_id` file is regenerated",
        effect=expect_instance_id)

    def kept_id(c, d):
        (d / "ls" / "instance_id").write_text(
            "12345678-1234-4234-8234-123456789abc\n")

    def same_id(outcome, case_dir):
        value = (case_dir / "ls" / "instance_id").read_text().strip()
        if value != "12345678-1234-4234-8234-123456789abc":
            return f"an existing instance_id was replaced by {value}"
        return None
    add("local_settings_path/instance_id_reused", ACCEPT, kept_id,
        "subsequent runs reuse it", effect=same_id)

    logger = "can be either a path to a file on a local filesytem"
    add("logger/file_console", ACCEPT, lambda c, d: None,
        "meaning that all the output will be made to console",
        effect=expect_console_log, fetch_only=True)
    add("logger/file_path", ACCEPT,
        lambda c, d: c["logger"].update(file=str(d / "binsrv.log")), logger,
        effect=expect_file_log, fetch_only=True)
    add("logger/file_in_missing_directory", None,
        lambda c, d: c["logger"].update(file=str(d / "no" / "binsrv.log")),
        logger, fetch_only=True,
        note="the README does not say what an unwritable log file does")
    return cases


def json_cases(args, readme: Readme) -> list:
    ref = readme.ref("### JSON Configuration file")
    cases = []

    def text_case(name, expect, make, note=""):
        cases.append(Case("json/" + name, expect, make, ref, note=note))

    def dumped(case_dir):
        return json.dumps(base_config(case_dir, args), indent=2)
    text_case("valid", ACCEPT, dumped)
    text_case("empty_file", REJECT, lambda d: "")
    text_case("array", REJECT, lambda d: "[" + dumped(d) + "]")
    text_case("trailing_garbage", REJECT, lambda d: dumped(d) + "\n}")
    text_case("trailing_comma", REJECT,
              lambda d: dumped(d).rstrip().rstrip("}") + ",}")
    text_case("comment", REJECT, lambda d: "// comment\n" + dumped(d))
    text_case("byte_order_mark", None,
              lambda d: b"\xef\xbb\xbf" + dumped(d).encode())

    def duplicate(case_dir):
        text = dumped(case_dir)
        return text.replace('"server_id": 42,',
                            '"server_id": 42,\n    "server_id": "x",', 1)
    text_case("duplicate_key", None, duplicate,
              note="RFC 8259: names SHOULD be unique; the README is silent")
    text_case("large_file", None,
              lambda d: dumped(d) + " " * (1 << 20),
              note="over 1 MiB of whitespace; the README states no limit")
    return cases


def sample_cases(args, readme: Readme) -> list:
    """The README's and the repo's sample configurations, paths
    substituted."""
    cases = []
    repo = readme.path.parent

    def substituted(sample: dict, case_dir: Path, keyring) -> dict:
        config = copy.deepcopy(sample)
        config["instance"]["local_settings_path"] = str(case_dir / "ls")
        config["logger"]["file"] = str(case_dir / "binsrv.log")
        config["connection"]["host"] = "127.0.0.1"
        config["connection"]["port"] = args.port
        config["replication_source"]["port"] = args.port + 1
        if "keyring" in config:
            (case_dir / "keyring.json").write_text(
                keyring if isinstance(keyring, str) else json.dumps(keyring))
            config["keyring"]["uri"] = "file://" + str(case_dir /
                                                       "keyring.json")
        config["storage"]["backend"] = "file"
        config["storage"]["uri"] = "file://" + str(case_dir / "st")
        if "fs_buffer_directory" in config["storage"]:
            config["storage"]["fs_buffer_directory"] = str(case_dir / "buf")
        return config

    readme_config = readme.sample
    readme_keyring = readme.keyring_sample
    if readme_config is None or readme_keyring is None:
        return [Case("sample/readme_found", ACCEPT, None,
                     "README.md:?", note="sample config or keyring block "
                                          "not found in the README")]
    config_line, config_text = readme_config
    keyring_line, keyring_text = readme_keyring
    try:
        config_sample = json.loads(config_text)
        keyring_sample = keyring_text
    except ValueError as error:
        return [Case("sample/readme_config", ACCEPT, lambda d: config_text,
                     f"README.md:{config_line}", note=str(error))]
    cases.append(Case(
        "sample/readme_config", ACCEPT,
        lambda d: substituted(config_sample, d, keyring_sample),
        f"README.md:{config_line}", ticket=PBS160,
        note="with the README keyring sample (README.md:"
             f"{keyring_line}); storage turned into a local 'file' one"))
    cases.append(Case(
        "sample/readme_config_good_keyring", ACCEPT,
        lambda d: substituted(config_sample, d, GOOD_KEYRING),
        f"README.md:{config_line}",
        note="the README config with a keyring whose 'beta' key has 32 "
             "bytes"))
    readme_mode = config_sample["replication"]["mode"]

    def keyring_only(case_dir):
        config = base_config(case_dir, args, ("encryption",))
        (case_dir / "keyring.json").write_text(keyring_sample)
        return config
    cases.append(Case("sample/readme_keyring", ACCEPT, keyring_only,
                      f"README.md:{keyring_line}", ticket=PBS160,
                      note="the README keyring sample as the keyring of a "
                           "minimal config (KEK alpha)"))
    main_config = repo / "main_config.json"
    keyring_data = repo / "keyring_data.json"
    if main_config.is_file():
        repo_config = json.loads(main_config.read_text())
        repo_keyring = keyring_data.read_text() if keyring_data.is_file() \
            else json.dumps(GOOD_KEYRING)
        cases.append(Case(
            "sample/repo_main_config", ACCEPT,
            lambda d: substituted(repo_config, d, repo_keyring),
            "main_config.json:1", ticket=PBS160,
            note="main_config.json with keyring_data.json"))
    del readme_mode
    return cases


# ---------------------------------------------------------------------------
# checks of the README itself (no binlog_server run)
# ---------------------------------------------------------------------------

def leaf_paths(node, prefix=""):
    if isinstance(node, dict):
        for key, value in node.items():
            path = f"{prefix}.{key}" if prefix else key
            if isinstance(value, dict):
                yield from leaf_paths(value, path)
            else:
                yield path, value


def readme_checks(readme: Readme, runner: "Runner | None", args) -> list:
    results = []

    def record(name, problems, line="", ticket=DOC, **extra):
        result = {"case": "readme/" + name, "ok": not problems,
                  "readme": line or "README.md"}
        if problems:
            result["problems"] = problems
            result["ticket"] = ticket
        result.update(extra)
        results.append(result)

    table = set(OPTION_BY_KEY)
    documented = set(readme.bullets)
    problems = []
    for key in sorted(documented - table):
        problems.append(f"README.md:{readme.bullets[key][0]} documents "
                        f"'{key}', which the configuration does not have")
    for key in sorted(table - documented):
        problems.append(f"'{key}' has no '- `<{key}>`' bullet in the README")
    record("options_match_table", problems,
           f"README.md:{readme.config_range[0]}")

    problems = []
    if readme.sample is None:
        problems.append("no sample configuration block found")
    else:
        line, text = readme.sample
        try:
            sample = json.loads(text)
        except ValueError as error:
            sample = {}
            problems.append(f"the sample does not parse: {error}")
        kinds = {"uint16": int, "uint32": int, "bool": bool}
        for path, value in leaf_paths(sample):
            if path not in documented:
                problems.append(f"sample key '{path}' (README.md:{line}) "
                                f"has no bullet")
            row = OPTION_BY_KEY.get(path)
            if row is None:
                problems.append(f"sample key '{path}' is not an option")
                continue
            want = kinds.get(row["kind"], str)
            if type(value) is not want:
                problems.append(f"sample '{path}' is {type(value).__name__}"
                                f", the option is {row['kind']}")
            if row["kind"] == "enum" and value not in row["values"]:
                problems.append(f"sample '{path}' = {value!r} is not a "
                                f"documented value")
        record("sample_keys_documented", problems,
               f"README.md:{readme.sample[0] if readme.sample else '?'}")

    problems = []
    for key, (line, optional, _) in sorted(readme.bullets.items()):
        row = OPTION_BY_KEY.get(key)
        if row is None:
            continue
        if optional and row["presence"] == "required":
            problems.append(f"README.md:{line}: '{key}' marked optional")
        if not optional and row["presence"] == "optional" and \
                key != "telemetry.enabled":
            problems.append(f"README.md:{line}: '{key}' not marked optional")
    record("optional_markers", problems)

    problems = []
    for row in OPTIONS:
        if row["kind"] != "enum":
            continue
        values = readme.documented_values(row["key"])
        if values is None:
            problems.append(f"no value list found for '{row['key']}'")
        elif values != row["values"]:
            problems.append(f"'{row['key']}': README lists {values}, the "
                            f"harness table {row['values']}")
    record("enumerated_values", problems)

    problems = []
    size_line = readme.find_line("`<storage.checkpoint_size>` (optional)")
    for number in range(size_line or 1, (size_line or 1) + 8):
        line = readme.lines[number - 1]
        match = re.match(r"^\s+- '([A-Z])' \(e\.g\. \"42\w\"\) means "
                         r"'2\^(\d+)' multiplier \('42 \* ([^']+)' bytes\)",
                         line)
        if not match:
            continue
        suffix, power, expression = match[1], int(match[2]), match[3]
        if SIZE_SHIFTS.get(suffix) != power:
            problems.append(f"README.md:{number}: '{suffix}' = 2^{power}, "
                            f"expected 2^{SIZE_SHIFTS.get(suffix)}")
        if evaluate_product(expression) != 2 ** power:
            problems.append(f"README.md:{number}: '{suffix}' means "
                            f"'2^{power}' but the example is "
                            f"'42 * {expression}' bytes")
    for key in ("storage.checkpoint_size", "replication.rewrite.file_size"):
        text = readme.bullet_text(key)
        match = re.search(r"\\d\+\\\[([A-Za-z]+)\\\]\?", text)
        if not match or set(match[1]) != set(SIZE_SHIFTS):
            problems.append(f"'{key}': suffix set "
                            f"{match[1] if match else None} in the README")
    time_line = readme.find_line("`<storage.checkpoint_interval>` "
                                 "(optional)")
    for number in range(time_line or 1, (time_line or 1) + 6):
        line = readme.lines[number - 1]
        match = re.match(r"^\s+- '([a-z])' \(e\.g\. \"42\w\"\) means "
                         r"\w+ \('42 \* ([^']+)' seconds\)", line)
        if match and evaluate_product(match[2]) != \
                TIME_MULTIPLIERS[match[1]]:
            problems.append(f"README.md:{number}: '{match[1]}' = "
                            f"{match[2]}")
    record("unit_multipliers", problems)

    problems = []
    line = readme.find_line("The minimal allowed value of this parameter is")
    match = re.search(r"is `(\d+)` bytes", readme.lines[line - 1]) \
        if line else None
    if not match or int(match[1]) != OPTION_BY_KEY[
            "replication.rewrite.file_size"]["min"]:
        problems.append("minimum rewrite file size not found / changed")
    record("rewrite_file_size_minimum", problems,
           f"README.md:{line}" if line else "")

    problems = []
    for row in OPTIONS:
        if readme.find_line(row["anchor"]) is None:
            problems.append(f"'{row['key']}': anchor not found: "
                            f"{row['anchor']!r}")
    for name, _, anchor in SECTIONS:
        if readme.find_line(anchor) is None:
            problems.append(f"section '{name}': anchor not found: "
                            f"{anchor!r}")
    record("anchors_present", problems, ticket="harness drift")

    problems = []
    for start, language, body in readme.blocks:
        if language != "json":
            continue
        try:
            json.loads(body)
        except ValueError as error:
            problems.append(f"README.md:{start + error.lineno - 1}: "
                            f"{error.msg}")
    record("json_blocks_parse", problems)

    if runner is not None:
        case_dir = runner.new_case_dir()
        outcome = runner.load(case_dir, base_config(case_dir, args))
        problems = []
        try:
            actual = json.loads(runner.run(
                "list", case_dir, case_dir / "config.json")["out"])
        except ValueError:
            actual = {}
        block = readme.block_after("./binlog_server list config.json")
        try:
            documented_keys = set(json.loads(block[1])) if block else set()
        except ValueError:
            documented_keys = set()
        if set(actual) != documented_keys:
            problems.append(
                f"'list' prints keys {sorted(actual)}, the README example "
                f"(README.md:{block[0] if block else '?'}) has "
                f"{sorted(documented_keys)}")
        del outcome
        record("list_output_keys", problems,
               f"README.md:{block[0] if block else '?'}")
    return results


# ---------------------------------------------------------------------------
# main
# ---------------------------------------------------------------------------

def run_case(runner: Runner, case: Case) -> dict:
    result = {"case": case.name, "readme": case.readme}
    if case.build is None:
        return dict(result, ok=False, why=case.note)
    case_dir = runner.new_case_dir()
    try:
        config = case.build(case_dir)
        outcome = runner.load(case_dir, config)
    finally:
        for path in case_dir.rglob("*"):
            if path.is_dir() and not path.is_symlink():
                path.chmod(path.stat().st_mode | stat.S_IWUSR)
    verdicts = {"list": outcome["list"], "fetch": outcome["fetch"]}
    if case.fetch_only:
        decided = outcome["fetch"]
    elif case.list_only:
        decided = outcome["list"]
    elif outcome["list"] == outcome["fetch"]:
        decided = outcome["list"]
    else:
        decided = "split"
    result.update(expected=case.expect or "unspecified", outcome=decided,
                  **verdicts)
    if outcome["list"] == REJECT:
        result["list_message"] = outcome["list_message"]
    if outcome["fetch"] == REJECT and outcome["fetch_message"]:
        result["fetch_message"] = outcome["fetch_message"]
    if outcome["fetch_timed_out"]:
        result["fetch_timed_out"] = True
    problems = []
    if case.expect is not None and decided != case.expect:
        problems.append(f"README: {case.expect}; PBS: {decided}")
    if case.effect is not None and decided == ACCEPT:
        problem = case.effect(outcome, case_dir)
        if problem:
            problems.append(problem)
    if case.rejection is not None and decided == REJECT:
        for command in ("list", "fetch"):
            message = outcome.get(f"{command}_message")
            problem = case.rejection(message) if message else None
            if problem:
                problems.append(f"{command}: {problem}")
    if case.expect is None:
        result["recorded_only"] = True
    if case.note:
        result["note"] = case.note
    result["ok"] = not problems
    if problems:
        result["problems"] = problems
        result["ticket"] = case.ticket or "NEW"
    return result


def port_is_closed(port: int) -> bool:
    try:
        socket.create_connection(("127.0.0.1", port), timeout=1).close()
        return False
    except OSError:
        return True


def main():
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    parser.add_argument("--binsrv", type=Path, required=True)
    parser.add_argument("--workdir", type=Path, required=True)
    parser.add_argument("--readme", type=Path,
                        default=Path(__file__).resolve().parents[2] /
                        "README.md",
                        help="the README to take the contract from "
                             "(default: the one of this checkout); "
                             "main_config.json / keyring_data.json are "
                             "taken from its directory")
    parser.add_argument("--port", type=int, default=34200,
                        help="a closed port for 'fetch' to fail to connect "
                             "to; +1 and +2 are used in the configurations "
                             "but never opened")
    parser.add_argument("--mode", choices=["position", "gtid"],
                        default="position",
                        help="replication.mode of the base configuration")
    parser.add_argument("--mysql-basedir", type=Path,
                        help="not used (accepted for the nightly's common "
                             "arguments)")
    parser.add_argument("--cases", nargs="*",
                        help="run only cases matching these shell patterns")
    args = parser.parse_args()
    args.binsrv = args.binsrv.expanduser().resolve()
    args.workdir = args.workdir.expanduser().resolve()
    args.readme = args.readme.expanduser().resolve()
    args.workdir.mkdir(parents=True, exist_ok=True)
    if not port_is_closed(args.port):
        parser.error(f"something listens on port {args.port}; 'fetch' must "
                     f"fail to connect there")
    readme = Readme(args.readme)
    runner = Runner(args)

    def wanted(name: str) -> bool:
        return not args.cases or any(fnmatch.fnmatchcase(name, pattern)
                                     for pattern in args.cases)

    results = []

    def record(result: dict):
        print(json.dumps(result), flush=True)
        results.append(result)

    for result in readme_checks(readme, runner, args):
        if wanted(result["case"]):
            record(result)
    cases = sample_cases(args, readme)
    for row in OPTIONS:
        cases += option_cases(row, args, readme)
    cases += section_cases(args, readme)
    cases += rule_cases(args, readme)
    cases += json_cases(args, readme)
    seen = set()
    for case in cases:
        if case.name in seen or not wanted(case.name):
            continue
        seen.add(case.name)
        try:
            record(run_case(runner, case))
        except (OSError, subprocess.SubprocessError, ValueError,
                KeyError, TypeError) as error:
            record({"case": case.name, "ok": False,
                    "why": f"{type(error).__name__}: {error}"})
    failures = [result for result in results if not result.get("ok")]
    by_ticket = {}
    for result in failures:
        by_ticket.setdefault(result.get("ticket", "harness error"),
                             []).append(result["case"])
    print(json.dumps({
        "cases": len(results), "failures": len(failures),
        "recorded_only": sum(1 for result in results
                             if result.get("recorded_only")),
        "options": len(OPTIONS),
        "by_ticket": {ticket: len(names)
                      for ticket, names in sorted(by_ticket.items())},
        "new": by_ticket.get("NEW", []),
        "passed": not failures}), flush=True)
    (args.workdir / "results.json").write_text(json.dumps(results, indent=2))
    return 1 if failures else 0


if __name__ == "__main__":
    sys.exit(main())
