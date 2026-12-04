#!/bin/bash
# usage: run_tlc.sh <model> [extra TLC args]   e.g. run_tlc.sh fs_consec
# needs Java 11+ and tla2tools.jar (https://github.com/tlaplus/tlaplus/releases);
# set JAVA and TLA2TOOLS if they are not 'java' and ./tla2tools.jar
set -e
cd "$(dirname "$0")"
m=$1; shift
exec "${JAVA:-java}" -XX:+UseParallelGC -cp "${TLA2TOOLS:-tla2tools.jar}" tlc2.TLC \
  -workers auto -cleanup -metadir "${TMPDIR:-/tmp}/pbs-tlc-$m" \
  -config "MC_$m.cfg" "$@" "MC_$m.tla"
