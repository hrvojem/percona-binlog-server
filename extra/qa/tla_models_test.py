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

"""The TLA+ models in extra/qa/tla, model-checked with TLC, and the
storage model checked against the binary.

Cases (one JSON line each, 'ok' and the TLC verdict):

  model/<name>   TLC on MC_<name>.tla. A model of the code as it is passes
                 when TLC finds no error; 'fs_gap', 'pull_exit',
                 'pullpos_reset', 'listener_crash' and
                 'listener_gtid_split' show known bugs (tickets 106, 102,
                 25 (PBS-141), 107 and 89 (PBS-165)) and fail until fixed.
  conform        every storage shape the storage models reach after a
                 crash (fs_consec, fs_gap, s3_consec) is rebuilt as a real
                 storage and 'binlog_server fetch' (to a closed port, so
                 only the recovery runs) must decide as the model does:
                 refuse the same shapes, remove the same leftovers, truncate
                 the same binlog (tla/shapes.py, tla/conform.py).

A change to the storage write order, the recovery or pull's reconnect
logic that the models do not describe fails here: update the model with
the code.

Needs Java 11+ (--java) and tla2tools.jar (--tla2tools). --mysql-basedir,
--port and --mode are accepted for the nightly's sake and not used.
"""

import argparse
import json
import re
import shutil
import subprocess
import sys
import time
from pathlib import Path

TLA = Path(__file__).resolve().parent / "tla"
# (model, expected TLC outcome): None = no error
MODELS = [
    ("fs_consec", None), ("s3_consec", None), ("s3_big", None),
    ("fs_big", None),
    ("fs_gap", "Invariant Recoverable is violated"),
    ("pull_exitsafe", None), ("pull_exitknown", None),
    ("pull_retry", None),
    ("pull_exit", "Invariant ExitOnlyWhenHopeless is violated"),
    ("pullpos", None),
    ("pullpos_reset", "Invariant StoredIsSourcePrefix is violated"),
    ("listener_nocrash", None),
    ("listener_crash", "Invariant NoReaderError is violated"),
    ("listener_gtid_nosplit", None),
    ("listener_gtid_split", "Invariant NothingAfterRotate is violated"),
]
# the models whose states feed the conformance check
DUMP_MODELS = ["fs_consec", "fs_gap", "s3_consec"]


def tlc(args, model: str, extra: list, workdir: Path, timeout: int) -> dict:
    command = [str(args.java), "-XX:+UseParallelGC", "-cp",
               str(args.tla2tools), "tlc2.TLC", "-workers", "auto",
               "-cleanup", "-deadlock", "-metadir",
               str(workdir / "states" / model)] + extra + [
        "-config", f"MC_{model}.cfg" if "-dump" not in extra
        else str(workdir / f"MC_{model}.dump.cfg"), f"MC_{model}.tla"]
    started = time.monotonic()
    try:
        run = subprocess.run(command, cwd=TLA, capture_output=True,
                             text=True, timeout=timeout)
        output, code = run.stdout + run.stderr, run.returncode
    except subprocess.TimeoutExpired:
        return {"error": f"TLC timed out after {timeout} s",
                "seconds": timeout}
    errors = re.findall(r"^Error: (.+)$", output, re.M)
    states = re.search(r"([\d,]+) distinct states found", output)
    result = {"exit": code, "seconds": round(time.monotonic() - started, 1),
              "distinct_states": states[1] if states else None}
    # the first error line names the violation; later ones are the trace
    if errors:
        result["error"] = errors[0].rstrip(".")
        trace = re.findall(r"^State \d+: <(\w+)", output, re.M)
        if trace:
            result["trace"] = trace[:40]
    elif "No error has been found" not in output:
        result["error"] = "TLC did not finish: " + output[-400:]
    for leftover in TLA.glob(f"MC_{model}_TTrace_*"):
        leftover.unlink()
    return result


def model_case(args, model: str, expected: "str | None",
               workdir: Path) -> dict:
    result = {"case": f"model/{model}"}
    result.update(tlc(args, model, [], workdir, args.model_timeout))
    found = result.get("error")
    if expected is None:
        result["ok"] = found is None
    else:
        # a known violation: still failing is the expected state; anything
        # else (another error, or none) must be looked at
        result["expected_error"] = expected
        result["ok"] = False
        if found is None:
            result["note"] = "no longer violated: fixed? update the model"
        elif not found.startswith(expected):
            result["note"] = "a different error than the known one"
    return result


def conform_case(args, workdir: Path) -> dict:
    result = {"case": "conform"}
    dumps = []
    for model in DUMP_MODELS:
        config = (TLA / f"MC_{model}.cfg").read_text()
        (workdir / f"MC_{model}.dump.cfg").write_text(
            "\n".join(line for line in config.splitlines()
                      if not line.startswith("INVARIANTS")) + "\n")
        dump = workdir / f"dump_{model}"
        run = tlc(args, model, ["-dump", str(dump)], workdir,
                  args.model_timeout)
        if run.get("error"):
            result.update(ok=False, dump_error=f"{model}: {run['error']}")
            return result
        dumps.append(str(dump) + ".dump")
    shapes = workdir / "shapes.json"
    with shapes.open("w") as out:
        extracted = subprocess.run(
            [sys.executable, str(TLA / "shapes.py")] + dumps, stdout=out,
            stderr=subprocess.PIPE, text=True)
    if extracted.returncode != 0:
        result.update(ok=False, shapes_error=extracted.stderr[-400:])
        return result
    run = subprocess.run(
        [sys.executable, str(TLA / "conform.py"), str(shapes),
         str(args.binsrv), "synthetic", str(workdir / "conform")],
        capture_output=True, text=True, timeout=args.conform_timeout)
    lines = [json.loads(line) for line in run.stdout.splitlines()
             if line.startswith("{")]
    summary = lines[-1] if lines else {}
    result["shapes"] = summary.get("cases")
    result["disagree"] = summary.get("disagree")
    bad = [line for line in lines[:-1] if not line.get("agree")]
    if bad:
        result["first_disagreement"] = bad[0]
    result["ok"] = bool(lines) and summary.get("disagree") == 0
    if not lines:
        result["error"] = run.stderr[-400:]
    return result


def main():
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    parser.add_argument("--binsrv", type=Path, required=True)
    parser.add_argument("--workdir", type=Path, required=True)
    parser.add_argument("--java", type=Path, default=Path("java"))
    parser.add_argument("--tla2tools", type=Path, required=True)
    parser.add_argument("--models", default="",
                        help="comma-separated models (default: all), "
                        "'conform' for the conformance check")
    parser.add_argument("--model-timeout", type=int, default=900)
    parser.add_argument("--conform-timeout", type=int, default=900)
    # accepted for the nightly's sake, not used
    parser.add_argument("--mysql-basedir", type=Path)
    parser.add_argument("--port", type=int)
    parser.add_argument("--mode")
    args = parser.parse_args()
    wanted = set(args.models.split(",")) if args.models else None

    shutil.rmtree(args.workdir, ignore_errors=True)
    args.workdir.mkdir(parents=True)
    results = []
    for model, expected in MODELS:
        if wanted is None or model in wanted:
            results.append(model_case(args, model, expected, args.workdir))
            print(json.dumps(results[-1]), flush=True)
    if wanted is None or "conform" in wanted:
        results.append(conform_case(args, args.workdir))
        print(json.dumps(results[-1]), flush=True)
    failed = [result["case"] for result in results if not result["ok"]]
    print(json.dumps({"cases": len(results), "failures": len(failed),
                      "failed": failed}))
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())
