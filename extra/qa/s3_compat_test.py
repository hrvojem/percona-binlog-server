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

"""binlog_server's S3 storage against one S3-compatible server.

The nightly's S3 tests all run against Versity S3 Gateway; this one runs
the S3 requests that differ most between servers against any of them
(MinIO, Garage, SeaweedFS: extra/qa/s3_compat_servers.sh starts them), with
the bucket mounted as files (rclone) under '--s3-bucket-dir' for the checks:

  basic          a few transactions and rotations, 'fetch', then 'list',
                 'search_by_timestamp' and 'search_by_gtid_set' (GTID mode);
  many_binlogs   more than 1,000 objects in the storage, so every listing
                 needs ListObjectsV2 pagination (position mode: 1,100
                 source binlogs; GTID mode: 1,300 transactions of 3 KB in
                 4 KiB rewrite binlogs): 'fetch', 'list' (every binlog), a
                 second 'fetch' (resumes after listing them),
                 'purge_binlogs' of all but the last 50 and 'list' again;
                 reading every binlog through the mount takes about 25
                 minutes, so all are listed and a sample compared;
  multipart      a 20 MB row (the CRT client uploads objects above 8 MiB in
                 parts) and a 40 MB binlog, then a further transaction (the
                 binlog uploaded again);
  prefixes       storage prefixes 'a/b/c' (nested), 'a b' (a space),
                 'a%20b' (encoded), 'v1.2', 'x//y' and 'x/../y': each
                 'fetch' must either store an exact copy that 'list' finds,
                 or fail cleanly; where the objects end up is recorded (a
                 key the mount cannot show, such as a literal '..', is
                 checked through 'list' only);
  nested_tmp     an object '<prefix>/sub/x.tmp' below the storage: kept or
                 deleted (ticket 90) is recorded ('fetch' refuses a storage
                 holding any other object it does not know);
  bad_secret     a wrong secret key: 'fetch' must exit 1 in time with an
                 error naming the S3 failure;
  missing_bucket a bucket that does not exist: the same.

Every binlog_server run must end (exit 0 or 1, within its timeout); a
'fetch' that ran to the end must leave each binlog equal to the source's,
byte for byte (position mode; GTID mode compares the transactions, rewrite
mode). One JSON line per case, with the server's name. Example:

  PYTHONPATH=~/ws/qa/pylib python3 s3_compat_test.py --server minio \\
    --mysql-basedir ~/ws/dist/mysql-8.4.8-linux-glibc2.28-x86_64-minimal \\
    --binsrv ~/ws/percona-binlog-server-build-debug_gcc14/binlog_server \\
    --workdir ~/ws/s3compat/run-minio --s3-endpoint 127.0.0.1:9100 \\
    --s3-bucket pbs-compat --s3-bucket-dir ~/ws/s3compat/mnt/minio
"""

import argparse
import json
import os
import shutil
import subprocess
import sys
import time
import urllib.parse
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

import fetch_crash_test as harness  # noqa: E402

RUN_TIMEOUT = 600
CASES = ["basic", "many_binlogs", "multipart", "prefixes", "nested_tmp",
         "bad_secret", "missing_bucket"]
PREFIXES = ["a/b/c", "a b", "a%20b", "v1.2", "x//y", "x/../y"]


class Case(Exception):
    """A case's failure."""


def run_pbs(binsrv, mode: str, *args, timeout: int = RUN_TIMEOUT) -> tuple:
    """Runs 'binlog_server <mode> <config> <args>'; returns (exit code,
    stdout, stderr)."""
    binsrv.write_config()
    environment = dict(os.environ, AWS_EC2_METADATA_DISABLED="true")
    try:
        result = subprocess.run(
            [str(binsrv.binary), mode, str(binsrv.config_path), *args],
            capture_output=True, text=True, timeout=timeout, env=environment)
    except subprocess.TimeoutExpired:
        raise Case(f"'{mode}' did not end in {timeout} s\n"
                   f"{binsrv.log_tail()}")
    if result.returncode not in (0, 1):
        raise Case(f"'{mode}' exited with {result.returncode}\n"
                   f"{result.stderr[-1500:]}\n{binsrv.log_tail()}")
    return result.returncode, result.stdout, result.stderr


def fetch(binsrv) -> None:
    code, _, stderr = run_pbs(binsrv, "fetch")
    if code != 0:
        raise Case(f"'fetch' exited with {code}\n{stderr[-800:]}\n"
                   f"{binsrv.log_tail()}")


def listed(binsrv) -> list:
    code, stdout, stderr = run_pbs(binsrv, "list")
    if code != 0:
        raise Case(f"'list' exited with {code}: {stdout[-500:]}"
                   f"{stderr[-500:]}")
    return json.loads(stdout)["result"]


def wait_visible(path: Path, seconds: float = 10) -> None:
    """The rclone mount lists without a cache, but give it a moment."""
    deadline = time.monotonic() + seconds
    while not path.exists() and time.monotonic() < deadline:
        time.sleep(0.2)


def check_copy(server, binsrv, gtid_mode: bool, sample: bool = False) -> int:
    """Each of the source's binlogs stored exactly (position mode) or the
    source's transactions stored in order (GTID mode, rewrite mode). With
    'sample' (position mode), every binlog must be listed but only the
    first 5 and the last 20 are compared."""
    names = server.binlog_names()
    if gtid_mode:
        stored = []
        for entry in sorted(p for p in binsrv.storage.iterdir()
                            if p.name.startswith("binlog.0") and
                            p.suffix not in (".json", ".tmp")):
            stored += harness.transactions_of(entry.read_bytes())
        source = []
        for name in names:
            source += harness.transactions_of(server.binlog_as_sent(name))
        if stored != source:
            raise Case(f"stored {len(stored)} transactions, the source "
                       f"has {len(source)} (or they differ)")
        return len(source)
    if sample:
        present = set(os.listdir(binsrv.storage))
        missing = [name for name in names if name not in present]
        if missing:
            raise Case(f"{len(missing)} binlogs not in the storage, "
                       f"{missing[:3]}...")
        names_checked = names[:5] + names[-20:]
    else:
        names_checked = names
    for name in names_checked:
        path = binsrv.storage / name
        wait_visible(path)
        if not path.exists():
            raise Case(f"{name} is not in the storage")
        stored = path.read_bytes()
        source = server.binlog_as_sent(name)
        # the storage writes a binlog's preamble together with its first
        # transaction (as fetch_crash_test.py allows)
        if name == names[-1] and stored == harness.BINLOG_MAGIC and \
                not harness.holds_transactions(source):
            continue
        if stored != source:
            raise Case(f"{name} differs from the source's "
                       f"({path.stat().st_size} vs "
                       f"{server.binlog_path(name).stat().st_size} bytes)")
    return len(names)


def write_rows(server, count: int, size: int = 200) -> None:
    server.sql("".join(
        f"INSERT INTO qa.t (payload) VALUES (REPEAT('x', {size}));"
        for _ in range(count)))


def case_basic(server, binsrv, gtid_mode, out) -> dict:
    write_rows(server, 20)
    server.sql("FLUSH BINARY LOGS")
    write_rows(server, 20, 30000)
    server.sql("FLUSH BINARY LOGS")
    write_rows(server, 5)
    fetch(binsrv)
    checked = check_copy(server, binsrv, gtid_mode)
    entries = listed(binsrv)
    result = out
    result.update({"binlogs_checked": checked, "listed": len(entries)})
    if not gtid_mode and len(entries) != len(server.binlog_names()):
        raise Case(f"'list' shows {len(entries)} binlogs, the source has "
                   f"{len(server.binlog_names())}")
    code, stdout, _ = run_pbs(binsrv, "search_by_timestamp",
                              time.strftime("%Y-%m-%dT%H:%M:%S",
                                            time.gmtime(time.time() + 60)))
    result["search_by_timestamp"] = json.loads(stdout).get("status")
    if code != 0:
        raise Case(f"'search_by_timestamp' exited with {code}: "
                   f"{stdout[-400:]}")
    if gtid_mode:
        gtids = server.sql("SELECT @@GLOBAL.GTID_EXECUTED").strip()
        code, stdout, _ = run_pbs(binsrv, "search_by_gtid_set", gtids)
        result["search_by_gtid_set"] = json.loads(stdout).get("status")
        if code != 0:
            raise Case(f"'search_by_gtid_set' exited with {code}: "
                       f"{stdout[-400:]}")
    return result


def case_many_binlogs(server, binsrv, gtid_mode, out) -> dict:
    if gtid_mode:
        # rewrite mode ignores the source's rotations and cuts its own
        # binlogs at file_size
        binsrv.rewrite_file_size = "4K"
        for _ in range(13):
            write_rows(server, 100, 3000)
    else:
        total = 1100
        for start in range(0, total, 100):
            server.sql("".join(
                "INSERT INTO qa.t (payload) VALUES ('m'); FLUSH BINARY LOGS;"
                for _ in range(min(100, total - start))))
    started = time.monotonic()
    fetch(binsrv)
    took = time.monotonic() - started
    objects = sum(1 for _ in binsrv.storage.iterdir())
    result = out
    result.update({"source_binlogs": len(server.binlog_names()),
                   "objects": objects, "fetch_seconds": round(took, 1)})
    if objects <= 1000:
        raise Case(f"only {objects} objects: pagination not reached")
    entries = listed(binsrv)
    result["listed"] = len(entries)
    if gtid_mode:
        # rewrite mode cuts its own binlogs; every transaction must be there
        check_copy(server, binsrv, gtid_mode)
    else:
        if len(entries) != len(server.binlog_names()):
            raise Case(f"'list' shows {len(entries)} of "
                       f"{len(server.binlog_names())} binlogs")
        check_copy(server, binsrv, gtid_mode, sample=True)
    write_rows(server, 3)
    started = time.monotonic()
    fetch(binsrv)
    result["second_fetch_seconds"] = round(time.monotonic() - started, 1)
    check_copy(server, binsrv, gtid_mode, sample=True)
    names = [entry["name"] for entry in listed(binsrv)]
    keep = 50
    victim = names[-keep - 1]
    code, stdout, stderr = run_pbs(binsrv, "purge_binlogs", victim)
    if code != 0:
        raise Case(f"'purge_binlogs {victim}' exited with {code}: "
                   f"{stdout[-400:]}{stderr[-400:]}")
    after = [entry["name"] for entry in listed(binsrv)]
    result["listed_after_purge"] = len(after)
    if after != names[-keep:]:
        raise Case(f"after purging up to {victim}, 'list' shows "
                   f"{len(after)} binlogs starting at "
                   f"{after[:1]}, expected {names[-keep:][:1]}")
    return result


def case_multipart(server, binsrv, gtid_mode, out) -> dict:
    write_rows(server, 1, 20 * 1024 * 1024)
    server.sql("FLUSH BINARY LOGS")
    write_rows(server, 4, 10 * 1024 * 1024)
    fetch(binsrv)
    check_copy(server, binsrv, gtid_mode)
    write_rows(server, 2)
    fetch(binsrv)
    checked = check_copy(server, binsrv, gtid_mode)
    out["binlogs_checked"] = checked
    out["largest_object"] = max(p.stat().st_size
                                for p in binsrv.storage.iterdir())
    return out


def case_prefixes(server, binsrv, gtid_mode, s3) -> dict:
    write_rows(server, 10)
    server.sql("FLUSH BINARY LOGS")
    write_rows(server, 10)
    outcomes = {}
    bad = []
    original = s3.prefix
    for prefix in PREFIXES:
        s3.prefix = f"{original}/{prefix}"
        # binlog_server decodes a percent-encoded prefix ('a%20b' -> 'a b')
        binsrv.storage = s3.bucket_dir / os.path.normpath(
            urllib.parse.unquote(s3.prefix))
        binsrv.log_path.unlink(missing_ok=True)
        code, _, stderr = run_pbs(binsrv, "fetch")
        outcome = {"exit": code}
        # where the objects went: every directory below the case's prefix
        # holding a binlog.index
        found = sorted(str(p.parent.relative_to(s3.bucket_dir / original))
                       for p in (s3.bucket_dir / original).rglob(
                           "binlog.index"))
        outcome["stored_at"] = found
        if code == 0:
            entries = listed(binsrv)
            outcome["listed"] = len(entries)
            if not found:
                outcome["copy"] = "not visible through the mount"
                # rewrite mode (GTID) cuts its own binlogs
                if not entries or (not gtid_mode and len(entries) !=
                                   len(server.binlog_names())):
                    bad.append(prefix)
                outcomes[prefix] = outcome
                shutil.rmtree(s3.bucket_dir / original, ignore_errors=True)
                continue
            try:
                check_copy(server, binsrv, gtid_mode)
                outcome["copy"] = "exact"
            except Case as error:
                outcome["copy"] = str(error)[:200]
                bad.append(prefix)
        else:
            outcome["error"] = (binsrv.log_tail(3)
                                .splitlines() or [""])[-1][-300:]
        outcomes[prefix] = outcome
        shutil.rmtree(s3.bucket_dir / original, ignore_errors=True)
    s3.prefix = original
    binsrv.storage = s3.bucket_dir / original
    if bad:
        raise Case(f"prefixes {bad}: exit 0 without an exact copy: "
                   f"{json.dumps(outcomes)[:1500]}")
    return {"prefixes": outcomes}


def case_nested_tmp(server, binsrv, gtid_mode, out) -> dict:
    write_rows(server, 10)
    fetch(binsrv)
    nested = binsrv.storage / "sub"
    nested.mkdir(exist_ok=True)
    (nested / "x.tmp").write_text("not binlog_server's")
    wait_visible(nested / "x.tmp")
    write_rows(server, 5)
    fetch(binsrv)
    check_copy(server, binsrv, gtid_mode)
    # ticket 90: binlog_server deletes it at a start for writing; the same
    # on every server is what this case checks
    out["tmp_kept"] = (nested / "x.tmp").exists()
    return out


def case_bad_access(binsrv, s3, what: str) -> dict:
    saved = (s3.secret_key, s3.bucket)
    if what == "bad_secret":
        s3.secret_key = "wrong" + s3.secret_key
    else:
        s3.bucket = "pbs-compat-missing"
    try:
        started = time.monotonic()
        code, stdout, stderr = run_pbs(binsrv, "fetch", timeout=180)
        took = time.monotonic() - started
    finally:
        s3.secret_key, s3.bucket = saved
    message = (binsrv.log_tail(4) + "\n" + stderr).strip()
    result = {"exit": code, "seconds": round(took, 1),
              "message": message.splitlines()[-1][-300:] if message else ""}
    if code != 1:
        raise Case(f"'fetch' with {what} exited with {code}")
    if "s3" not in message.lower() and "bucket" not in message.lower() and \
            "access" not in message.lower():
        raise Case(f"with {what} the error does not name the S3 failure: "
                   f"{message[-500:]}")
    return result


def main():
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    parser.add_argument("--server", required=True,
                        help="the S3 server's name, for the results")
    parser.add_argument("--mysql-basedir", type=Path, required=True)
    parser.add_argument("--binsrv", type=Path, required=True)
    parser.add_argument("--workdir", type=Path, required=True)
    parser.add_argument("--port", type=int, default=25400)
    parser.add_argument("--mode", choices=["position", "gtid"],
                        default="position")
    parser.add_argument("--s3-endpoint", required=True)
    parser.add_argument("--s3-bucket", default="pbs-compat")
    parser.add_argument("--s3-bucket-dir", type=Path, required=True)
    parser.add_argument("--s3-access-key", default="pbsaccesskey")
    parser.add_argument("--s3-secret-key", default="pbs/secret+key=1")
    parser.add_argument("--cases", default="",
                        help="comma-separated case names (default: all)")
    args = parser.parse_args()
    work = args.workdir.expanduser().resolve()
    work.mkdir(parents=True, exist_ok=True)
    gtid_mode = args.mode == "gtid"
    server = harness.MySQLServer(args.mysql_basedir.expanduser(),
                                 work / "mysql", args.port, gtid_mode)
    results = []
    server.start()
    try:
        for name in (args.cases.split(",") if args.cases else CASES):
            s3 = harness.S3Storage(
                args.s3_endpoint, args.s3_bucket,
                args.s3_bucket_dir.expanduser(), args.s3_access_key,
                args.s3_secret_key, f"compat-{args.mode}-{name}-{os.getpid()}")
            binsrv = harness.BinlogServer(args.binsrv.expanduser(),
                                          work / name, args.port, gtid_mode,
                                          s3)
            binsrv.reset()
            server.reset()
            result = {"server": args.server, "case": f"{args.mode}/{name}"}
            started = time.monotonic()
            try:
                if name in ("bad_secret", "missing_bucket"):
                    result.update(case_bad_access(binsrv, s3, name))
                elif name == "prefixes":
                    result.update(case_prefixes(server, binsrv, gtid_mode,
                                                s3))
                else:
                    globals()[f"case_{name}"](server, binsrv, gtid_mode,
                                              result)
                result["ok"] = True
            except Case as error:
                result.update({"ok": False,
                               "error": harness.describe_failure(error)})
            except Exception as error:  # the harness's own failure
                result.update({"ok": False, "error": "harness: " +
                               harness.describe_failure(error)})
            result["seconds"] = round(time.monotonic() - started, 1)
            results.append(result)
            print(json.dumps(result), flush=True)
            shutil.rmtree(s3.bucket_dir / s3.prefix, ignore_errors=True)
    finally:
        server.stop()
    (work / "results.json").write_text(json.dumps(results, indent=2))
    return 0 if all(result["ok"] for result in results) else 1


if __name__ == "__main__":
    sys.exit(main())
