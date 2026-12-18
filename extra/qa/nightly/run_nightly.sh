#!/bin/bash
# Nightly run of the percona-binlog-server tests on pbs-infra.
#
# Builds the tree in ~/ws/percona-binlog-server as it is (kept in sync from a
# workstation) in the existing debug_gcc14, asan_gcc14 and tsan_gcc14 build
# directories (see build_project.sh), runs the unit tests, then runs every
# Hegel property test case separately with many more cases than the default
# 100 (profiles in hegel.toml), several cases at a time (JOBS / TSAN_JOBS).
# The local S3-compatible server is brought up first so the storage and config
# property tests exercise the S3 backend (PBS_TEST_S3_*) instead of skipping
# it. Failures are compared with known_failures.txt.
#
# After the C++ stages, the whole binlog_streaming MTR suite runs with the
# debug build on MySQL 8.0, 8.4 and 9.7 (MTR_DISTS), and black-box QA
# harnesses from extra/qa run against MySQL 8.4: every night
# pull_replica_test.py, query_race_test.py, pull_heartbeat_test.py,
# pull_tls_test.py, pull_gtid_test.py, pull_gtid_set_test.py,
# telemetry_test.py, upgrade_test.py (from the release in OLD_BINSRV),
# pull_variety_test.py, pull_replica_fault_test.py, pull_restart_test.py and
# a short fetch_crash_test.py run per mode on file and on S3 storage; and one
# of the heavier harnesses by day of the week (QA_ROTATION: the S3 and disk
# fault sweeps, the network fault test, the listener fuzzer, the source
# change test, the over-4-GiB binlog test and the many-readers / shutdown
# test). Their
# failures are compared with mtr_known_failures.txt and qa_known_failures.txt
# (see nightly_stages.py, which runs those stages). QA_ROTATION_DAY (1-7 for
# Monday-Sunday, a comma list, 'all' or 'none'; default today's weekday)
# picks the rotation's set, e.g. to try Tuesday's set now:
#   QA_ROTATION_DAY=2 STAGES=qa OUT_DIR=~/ws/qa/nightly-try \
#     ~/ws/nightly/run_nightly.sh
#
# The release stage builds release_gcc14 (the project's RelWithDebInfo preset:
# -O2, NDEBUG, against release builds of Boost and the AWS SDK) in its own
# build directory, configuring it the first time, and runs its unit tests and
# every property test case like the C++ stage (profile nightly_release), but
# each case under a short wall-clock limit (RELEASE_CASE_TIMEOUT): without the
# assertions some known bugs loop forever instead of aborting (ticket 7, PBS-73), and
# a hang must come out as a TIMEOUT failure, not a stuck nightly. Then a short
# fetch_crash_test run uses the release binary. Release-only behaviour of a
# known failure is listed in known_failures.txt as 'release_gcc14:<case>'.
#
# The ubsan stage builds ubsan_gcc14 (the debug_gcc14 preset with
# UndefinedBehaviorSanitizer, against the debug builds of Boost and the AWS
# SDK) in its own build directory, configuring it the first time, and runs its
# unit tests and every property test case like the C++ stage (profile
# nightly_ubsan). A report does not stop a test (halt_on_error=0); a case
# with a 'runtime error:' line fails, and the unit tests' reports are
# collected through log_path, as ctest shows a passing test's output nowhere
# ('ubsan_gcc14:unit_tests' in known_failures.txt covers known ones).
#
# STAGES selects what runs (default "cpp mtr qa release ubsan"); without "cpp" the
# debug / ASan / TSan trees are not built and the existing binaries are used.
# "rotation" runs only the QA rotation (part of "qa"), e.g. to try a rotation
# entry: STAGES=rotation QA_ROTATION=1:pull_versions/ps-8.4 QA_ROTATION_DAY=1
# OUT_DIR runs into another directory instead of runs/<date> and then leaves
# history.tsv, the latest symlink and old runs alone, to try a stage out
# without touching the nightly's own results, e.g.
#   STAGES=mtr OUT_DIR=~/ws/qa/nightly-try ~/ws/nightly/run_nightly.sh
# (for the cpp / release stages keep OUT_DIR under $NIGHTLY: the property
# tests find hegel.toml in an ancestor of their working directory, e.g.
#   STAGES=release OUT_DIR=~/ws/nightly/try-release ...)
#
# Results: ~/ws/nightly/runs/<date>/summary.txt (also ~/ws/nightly/latest),
# one log per test case next to it, results.jsonl (one JSON line per test
# case: build, program, test case, status, ticket, reason, seconds) and
# run.json (start, revision, counts), and a line per night in
# ~/ws/nightly/history.tsv. Exits with 1 when there are new failures or a
# build fails.
set -uo pipefail
export PATH=/usr/local/bin:/usr/bin:/bin
# this host is outside EC2: without this, every S3 backend the tests create
# waits about 1.4 s on instance metadata lookups (ticket 16, PBS-84)
export AWS_EC2_METADATA_DISABLED=true

WS=${WS:-$HOME/ws}
SRC=${SRC:-$WS/percona-binlog-server}
NIGHTLY=${NIGHTLY:-$WS/nightly}
KEEP_DAYS=30
CASE_TIMEOUT=3600
# the release stage's limit per property test case: a release case of 500
# examples takes seconds to a few minutes, so anything near this is a hang
RELEASE_CASE_TIMEOUT=${RELEASE_CASE_TIMEOUT:-600}
# and its address-space limit per case (ulimit -v, MB): with the assertions
# compiled out, ticket 7 (PBS-73) makes indexed_event_block grow its index until
# std::bad_alloc, 8+ GB on this 16 GB host shared with other jobs
RELEASE_CASE_MEMORY_MB=${RELEASE_CASE_MEMORY_MB:-4096}
# property test cases run several at a time; each one is a separate process
# with its own Hegel database subtree, so they do not interfere. ThreadSanitizer
# cases are memory-heavy, so they use a smaller pool (16 cores, 15 GB on
# test-infra).
JOBS=${JOBS:-8}
TSAN_JOBS=${TSAN_JOBS:-4}
# compile jobs of every build; with ccache installed the build trees compile
# through it (use_ccache), so a rebuild after a merge reuses every object
# whose sources did not change
BUILD_JOBS=${BUILD_JOBS:-12}
STAGES=" ${STAGES:-cpp mtr qa release ubsan fuzz mull} "
# MTR stage: <series>:<distribution under $WS/dist>; its own build thread
# (ports) and var directories so it does not collide with manual MTR runs.
# A worker of build thread N uses ports 10000+10*N.. (30 per worker) and the
# rs_* tests make 'pull' listen 1000 above the server's port, so build thread
# 500 (ports 15000-15119 and 16000-16119 with 4 workers) stays clear of the
# automatic build threads (300-399: 13000-14999 including the +1000), e.g.
# a manual run with --build-thread=300.
MYSQL_SUFFIX=linux-glibc2.28-x86_64
MTR_DISTS=${MTR_DISTS:-"8.0:mysql-8.0.45-$MYSQL_SUFFIX 8.4:mysql-8.4.8-$MYSQL_SUFFIX-minimal 9.7:mysql-9.7.2-$MYSQL_SUFFIX-minimal"}
MTR_BUILD_THREAD=${MTR_BUILD_THREAD:-500}
MTR_PARALLEL=${MTR_PARALLEL:-4}
# fuzzing stage: the libFuzzer targets of fuzz/, each run for FUZZ_SECONDS
# with FUZZ_JOBS workers against its corpus in $WS/fuzz/corpus (kept between
# nights, started from $WS/fuzz/seeds, written by fuzz/make_seeds.py)
FUZZ_TARGETS=${FUZZ_TARGETS:-"event_stream_fuzzer listener_packet_fuzzer stored_binlog_fuzzer decoders_fuzzer"}
FUZZ_SECONDS=${FUZZ_SECONDS:-600}
FUZZ_JOBS=${FUZZ_JOBS:-12}
# mutation-testing stage (extra/qa/mull): weekly, on this day of the week
# (1 = Monday, 'all' for every run), with Mull unpacked under $WS/mull
MULL_DAY=${MULL_DAY:-7}
MULL_RUNNER=${MULL_RUNNER:-$WS/mull/pkg/usr/bin/mull-runner-20}
MULL_PLUGIN=${MULL_PLUGIN:-$WS/mull/pkg/usr/lib/mull-ir-frontend-20}
# QA-harness stage: one MySQL version, the Python libraries, a port range
QA_DIST=${QA_DIST:-8.4:mysql-8.4.8-$MYSQL_SUFFIX-minimal}
QA_PORT=${QA_PORT:-24470}
QA_RUNS=${QA_RUNS:-500}
QA_EXAMPLES=${QA_EXAMPLES:-10}
QA_STEPS=${QA_STEPS:-8}
# the previous release's binlog_server, for upgrade_test (built once from
# the pbs-0.4.1 tag with the release_gcc14 preset)
OLD_BINSRV=${OLD_BINSRV:-$WS/pbs-0.4.1-build/binlog_server}
# the S3 variant of fetch_crash_test, every night (the local S3 server)
QA_S3_EXAMPLES=${QA_S3_EXAMPLES:-5}
S3_BUCKET_DIR=${S3_BUCKET_DIR:-$WS/s3/data/pbs-mtr}
# shrinkray reduces the input of each new fuzz finding (a venv:
# python3 -m venv $WS/shrinkray-venv && $WS/shrinkray-venv/bin/pip install
# shrinkray); missing, the findings are kept as found
SHRINKRAY=${SHRINKRAY:-$WS/shrinkray-venv/bin/shrinkray}
FUZZ_SHRINK_SECONDS=${FUZZ_SHRINK_SECONDS:-600}
# tla_models_test: Java and the TLA+ tools (extra/qa/tla/README.md)
TLA_JAVA=${TLA_JAVA:-$WS/tla/jre/bin/java}
TLA_TOOLS=${TLA_TOOLS:-$WS/tla/tla2tools.jar}
# the rotation of the heavier QA harnesses: '<weekday>:<harness>/<mode>'
# (weekday 1-7 is Monday-Sunday, date +%u); 4-15 min a night (README.md)
QA_ROTATION=${QA_ROTATION:-"1:s3_fault_sweep/position 1:pull_versions/9.7 2:disk_fault_sweep/position 2:pull_versions/8.0 3:network_fault_test/position 3:large_binlog_test/position 4:listener_fuzz_test/position 4:listener_fuzz_test/gtid 4:source_change_test/position 4:source_change_test/gtid 4:pull_versions/ps-8.4 5:s3_fault_sweep/gtid 5:large_binlog_test_s3/position 6:disk_fault_sweep/gtid 6:pull_load_test/position 6:pull_versions/ps-9.7 7:network_fault_test/gtid 7:pull_soak_test/position 5:pull_soak_test/gtid 3:log_hygiene_test/position 6:log_hygiene_test/gtid 6:clock_test/position 7:clock_test/gtid 2:source_reply_test/position 5:source_reply_test/gtid 2:listener_exhaustion_test/position 5:file_security_test/position 1:hostile_source_test/position 3:secrets_exposure_test/position 4:upstream_tls_test/position 6:listener_replica_dos_test/gtid 2:metadata_tamper_test/position 6:metadata_tamper_test/gtid 7:listener_login_test/position 3:listener_command_fuzz_test/position 1:tls_config_test/position 4:replica_tamper_test/position 6:final_flush_test/position 7:replica_tamper_test/gtid 1:hostile_source_test/gtid 5:s3_upload_tamper_test/position 5:listener_command_fuzz_test_tls/gtid 2:checkpoint_loss_test/position 3:rewrite_attack_test/gtid 1:hostile_source_pull_test/position 6:hostile_source_pull_test_rewrite/gtid 2:purge_search_tamper_test/gtid 3:truncated_transaction_test/position 5:truncated_transaction_test/gtid 7:truncated_transaction_test_rewrite/gtid 5:damaged_binlog_consumers_test/position 7:damaged_binlog_consumers_test/gtid 2:keyring_test/position 4:keyring_test/gtid 3:resource_exhaustion_test/position 6:resource_exhaustion_test/gtid 1:stuck_storage_recovery_test/position 5:stuck_storage_recovery_test/gtid 2:pull_two_sided_attack_test/position 7:pull_two_sided_attack_test/gtid 1:hostile_source_pull_test_s3/position 3:truncated_transaction_test_s3/gtid 7:purge_search_tamper_test_s3/gtid 3:shadow_test/position 7:shadow_test/gtid 1:gtid_text_oracle_test/search 1:listener_differential_test/position 2:event_variety_test/gtid 2:pull_replica_test_mts/gtid 3:group_replication_test/gtid 3:gtid_text_oracle_test/metadata 4:listener_differential_test/gtid 4:source_change_test_gtid_mode/gtid 5:event_variety_test/position 5:pull_replica_test_mts/position 6:tla_models_test/tla 6:listener_differential_test_sgtid/position 7:source_change_test_gtid_mode/position 7:group_replication_test/position 2:reader_after_source_crash_test/position 1:backup_restore_test/gtid 4:backup_restore_test/position 2:kill_point_test/gtid 5:kill_point_test/position 3:restart_churn_test/gtid 4:final_flush_test/gtid 5:checksum_change_test/position 5:checksum_change_test/gtid 2:pull_reconnect_test/gtid 6:pull_reconnect_test/position"}
QA_ROTATION_DAY=${QA_ROTATION_DAY:-$(date -u +%u)}
# pull_versions on Percona Server: '<label>:<series>:<distribution under
# $WS/dist>' (8.4 is the release tarball, 9.7 a build of the 9.7 branch,
# ~/ws/ps-9.7-build.sh, which has the HNSW vector indexes)
PS_DISTS=${PS_DISTS:-"ps-8.4:8.4:Percona-Server-8.4.11-11-Linux.x86_64.glibc2.35-minimal ps-9.7:9.7:percona-server-9.7"}
# each fuzz connection takes about 1 s since the listener always does full
# caching_sha2_password authentication (PBS-10), 3000 would take 50 min
QA_FUZZ_CONNECTIONS=${QA_FUZZ_CONNECTIONS:-600}
# shadow_test: the Shadow simulator built with shadow-mysql.patch
SHADOW_BIN=${SHADOW_BIN:-$WS/shadow/install/bin/shadow}
# pull_soak_test: seconds of load (the run takes about 10 min more)
QA_SOAK_SECONDS=${QA_SOAK_SECONDS:-7200}
# release stage: one short fetch_crash_test run with the release binary
RELEASE_QA_EXAMPLES=${RELEASE_QA_EXAMPLES:-5}
# below this much free space (GB) on $WS the run builds and tests nothing and
# reports why (a full disk otherwise shows up as every build failing)
MIN_FREE_GB=${MIN_FREE_GB:-10}
export PYTHONPATH=${PYTHONPATH:-$WS/qa/pylib}
want() { [[ "$STAGES" == *" $1 "* ]]; }

exec 9> "$NIGHTLY/.lock"
flock -n 9 || { echo "another nightly run is in progress"; exit 0; }

day=$(date -u +%F)
out=${OUT_DIR:-$NIGHTLY/runs/$day}
rm -rf "$out"
mkdir -p "$out" "$NIGHTLY/hegel-db"
summary=$out/summary.txt
results_file=$out/results.jsonl
: > "$results_file"
started=$(date +%s)
started_utc=$(date -u "+%F %T")
# one JSON line per result: config, program, test case, status, ticket,
# reason, seconds
# prints one JSON result line to stdout (callers redirect it to the results
# file or a per-case file)
record() {
  python3 -c 'import json,sys; print(json.dumps(dict(zip(["config","program","test_case","status","ticket","reason","seconds"], sys.argv[1:7]+[int(sys.argv[7])]))))' "$@"
}
log() { echo "[$(date -u "+%F %T")] $*" | tee -a "$out/nightly.log"; }

# makes a build tree compile through ccache when it is installed; the
# launcher is set once per tree, and the first build after that compiles
# everything into the cache
use_ccache() {
  local build_dir=$1
  command -v ccache > /dev/null || return 0
  [ -f "$build_dir/CMakeCache.txt" ] || return 0
  grep -q '^CMAKE_CXX_COMPILER_LAUNCHER:.*ccache' "$build_dir/CMakeCache.txt" &&
    return 0
  log "compiling $(basename "$build_dir") through ccache from now on"
  cmake -DCMAKE_C_COMPILER_LAUNCHER=ccache \
    -DCMAKE_CXX_COMPILER_LAUNCHER=ccache "$build_dir" \
    > "$out/ccache-$(basename "$build_dir").log" 2>&1 ||
    log "could not set ccache for $build_dir (ccache-$(basename "$build_dir").log)"
}

# runs one property test case (meant to be backgrounded) and writes its
# outcome to "$status_dir/<test case>" as tab-separated fields the main loop
# aggregates afterwards: status, program, test case, ticket, reason, seconds,
# and the human-readable summary line. Reads $config / $work / $profile /
# $run_prefix / $status_dir / $case_timeout / $case_memory_kb / known[] from
# the enclosing config iteration. A known_failures.txt line
# '<config>:<test case>' takes precedence over a plain '<test case>' line for
# that build.
run_case() {
  local program=$1 binary=$2 test_case=$3
  local case_log=$out/$config-$test_case.log
  local case_started
  case_started=$(date +%s)
  local s3_cases=${PBS_TEST_S3_TEST_CASES:-}
  [ "$config" = debug_gcc14 ] && [ -n "${S3_DEBUG_TEST_CASES:-}" ] &&
    s3_cases=$S3_DEBUG_TEST_CASES
  (cd "$work" && { [ -z "$case_memory_kb" ] || ulimit -v "$case_memory_kb"; } &&
    env ${s3_cases:+PBS_TEST_S3_TEST_CASES=$s3_cases} \
    HEGEL_DEFAULT_PROFILE=$profile \
    timeout -k 30 "$case_timeout" "${run_prefix[@]}" "$binary" \
    --run_test="$test_case" > "$case_log" 2>&1)
  local rc=$?
  local case_seconds=$(( $(date +%s) - case_started ))
  local tsan_reports
  tsan_reports=$(grep -c "WARNING: ThreadSanitizer" "$case_log")
  # UndefinedBehaviorSanitizer reports do not change the exit code
  # (halt_on_error=0), so that one case shows all of them
  local ubsan_reports=0
  [ "$config" = ubsan_gcc14 ] &&
    ubsan_reports=$(grep -c "runtime error:" "$case_log")
  local ticket=${known[$config:$test_case]:-${known[$test_case]:-}}
  local status reason="" line=""
  if [ $rc -eq 0 ] && [ "$tsan_reports" -eq 0 ] &&
      [ "$ubsan_reports" -eq 0 ]; then
    rm -f "$case_log"
    if [ -n "$ticket" ]; then
      status=known-passed
      line="KNOWN PASSED  $config  $test_case  ($ticket; fixed, or not hit tonight?)"
    else
      status=passed
    fi
  else
    reason=$(grep -m1 -oE "Exception: .{0,150}" "$case_log")
    # 124: timeout's TERM worked, 137: the case ignored it and was killed
    local timed_out=""
    if [ $rc -eq 124 ] || [ $rc -eq 137 ]; then
      timed_out=" [TIMEOUT]"
      reason="TIMEOUT: no result after ${case_timeout}s (hang?)"
    fi
    [ "$tsan_reports" -gt 0 ] && reason="$tsan_reports ThreadSanitizer reports"
    [ "$ubsan_reports" -gt 0 ] &&
      reason="$ubsan_reports UndefinedBehaviorSanitizer reports: $(grep -m1 -oE "[^/ ]+:[0-9]+:[0-9]+: runtime error: .{0,100}" "$case_log")"
    grep -q "ERROR: AddressSanitizer" "$case_log" &&
      reason=$(grep -m1 -oE "ERROR: AddressSanitizer: .{0,120}" "$case_log")
    if [ -n "$ticket" ]; then
      status=known
      line="known         $config  $test_case  ($ticket)$timed_out"
    else
      status=new
      line="NEW FAILURE   $config  $test_case  $reason  ($(basename "$case_log"))"
    fi
  fi
  # separate files, so empty fields (ticket / reason / line) survive
  printf '%s' "$status" > "$status_dir/$test_case.status"
  printf '%s' "$line" > "$status_dir/$test_case.line"
  record "$config" "$program" "$test_case" "$status" "$ticket" "$reason" \
    "$case_seconds" > "$status_dir/$test_case.json"
}

# appends the results of one nightly_stages.py call (written to
# $stage_results / $stage_lines) to the run's results and counters; if the
# call failed (exit code $1) without recording anything, that counts as
# broken for build $2 / program $3
stage_results=$out/.stage-results.jsonl
stage_lines=$out/.stage-lines.txt
tally_stage() {
  local rc=$1 config=$2 program=$3 status
  if [ "$rc" -ne 0 ] && [ ! -s "$stage_results" ]; then
    record "$config" "$program" "" "no-test-cases" "" \
      "nightly_stages.py failed with exit code $rc, see nightly.log" 0 \
      > "$stage_results"
    echo "NO TEST CASES $config  $program  (nightly_stages.py failed with exit code $rc, see nightly.log)" \
      > "$stage_lines"
  fi
  while read -r status; do
    case $status in
      passed) passed=$((passed + 1)) ;;
      known-passed) unexpected_pass=$((unexpected_pass + 1)); passed=$((passed + 1)) ;;
      known) known_failed=$((known_failed + 1)) ;;
      new) new=$((new + 1)) ;;
      no-test-cases) broken=$((broken + 1)) ;;
      skipped) skipped=$((skipped + 1)) ;;
    esac
  done < <(python3 -c 'import json,sys
for line in open(sys.argv[1]):
    if line.strip(): print(json.loads(line)["status"])' "$stage_results")
  cat "$stage_results" >> "$results_file"
  local line
  while IFS= read -r line; do
    [ -n "$line" ] && results+=("$line")
  done < "$stage_lines"
  : > "$stage_results"
  : > "$stage_lines"
}

declare -A known
while read -r name ticket; do
  [[ -z "$name" || "$name" == \#* ]] && continue
  known[$name]=$ticket
done < "$NIGHTLY/known_failures.txt"

revision=$(git -C "$SRC" log -1 --format="%h %s" 2>/dev/null)
changed=$(git -C "$SRC" status --short -- src tests CMakeLists.txt 2>/dev/null | wc -l)
{
  echo "percona-binlog-server nightly, $day"
  echo "tree: $SRC at $revision ($changed paths differ from that commit)"
  echo
} > "$summary"

# Bring up the local S3-compatible server (idempotent) so the storage and
# config property tests run their S3 backend variants. The values match
# start_s3.sh / setup_test_environment.sh; these are local-only test
# credentials. If the server cannot be reached, leave PBS_TEST_S3_* unset so
# those variants skip rather than fail against a dead endpoint.
if [ -x "$WS/s3/start_s3.sh" ]; then
  # fd 9 (the run lock) is closed for it: the S3 server it may start keeps
  # running after the nightly, and would otherwise hold the lock and make
  # every later run exit with "another nightly run is in progress"
  "$WS/s3/start_s3.sh" 9>&- > "$out/s3-start.log" 2>&1 || true
fi
if curl -s -o /dev/null --max-time 5 http://127.0.0.1:9000/; then
  export PBS_TEST_S3_ENDPOINT=127.0.0.1:9000
  export PBS_TEST_S3_ACCESS_KEY=pbsaccesskey
  export PBS_TEST_S3_SECRET_KEY='pbs/secret+key=1'
  export PBS_TEST_S3_BUCKET=pbs-mtr
  log "S3 backend property variants enabled (127.0.0.1:9000, bucket pbs-mtr)"
  # nightly only: the storage '...OnS3' properties run 20 cases by default
  # (PBS_TEST_S3_TEST_CASES); the debug build runs more of them (they run
  # serially, and 100 cases in every build would add 1-3 hours a night)
  S3_DEBUG_TEST_CASES=${S3_DEBUG_TEST_CASES:-100}
  log "S3 storage property variants run $S3_DEBUG_TEST_CASES cases each in debug_gcc14, 20 elsewhere"
else
  log "S3 server not reachable; S3 property variants will be skipped"
fi

new=0; known_failed=0; passed=0; unexpected_pass=0; broken=0; skipped=0
results=()
: > "$stage_results"
: > "$stage_lines"
# builds that failed tonight (the later stages skip what needs them)
declare -A build_failed

# enough disk for the night? From 2026-11-07 to -09 every build failed on a
# full disk: a mysqld left running by a timed-out harness logged errors in a
# loop into a deleted error log (99 GB), which no file listing shows
free_gb=$(df --output=avail -BG "$WS" | tail -1 | tr -dc 0-9)
if [ "${free_gb:-0}" -lt "$MIN_FREE_GB" ]; then
  # space held by deleted files that processes still have open
  held=$(find /proc/[0-9]*/fd -lname '* (deleted)' -printf '%p\n' 2>/dev/null |
    while read -r fd; do stat -L -c '%s %n' "$fd" 2>/dev/null; done |
    awk '{split($2, part, "/"); size[part[3]] += $1}
         END {for (pid in size) if (size[pid] > 1e9)
                printf "pid %s %.1f GB; ", pid, size[pid] / 1e9}')
  reason="${free_gb} GB free on $WS, $MIN_FREE_GB GB needed (MIN_FREE_GB)"
  [ -n "$held" ] && reason="$reason; held by deleted open files: $held"
  log "NOT ENOUGH DISK: $reason"
  log "largest under $WS: $(du -xsh "$WS"/* 2>/dev/null | sort -rh | head -5 | tr '\n\t' '; ')"
  results+=("NOT ENOUGH DISK  $reason")
  record disk "" "free-space" "build-failed" "" "$reason" 0 >> "$results_file"
  broken=$((broken + 1))
  # nothing else runs tonight
  STAGES=" "
fi

cpp_configs=()
want cpp && cpp_configs+=(debug_gcc14 asan_gcc14 tsan_gcc14)
want release && cpp_configs+=(release_gcc14)
want ubsan && cpp_configs+=(ubsan_gcc14)
for config in "${cpp_configs[@]}"; do
  build_dir=$WS/percona-binlog-server-build-$config
  config_started=$(date +%s)
  targets=()
  run_prefix=()
  property_tests=()
  unit_env=()
  case_timeout=$CASE_TIMEOUT
  case_memory_kb=""
  case $config in
    release_gcc14)
      profile=nightly_release
      case_timeout=$RELEASE_CASE_TIMEOUT
      case_memory_kb=$(( RELEASE_CASE_MEMORY_MB * 1024 ))
      # the only tree the nightly configures itself (the others come from
      # setup_test_environment.sh / build_project.sh)
      if [ ! -f "$build_dir/CMakeCache.txt" ]; then
        log "configuring $config"
        cmake -S "$SRC" -B "$build_dir" --preset release_gcc14 \
          -DWITH_PROPERTY_TESTS=ON > "$out/configure-$config.log" 2>&1 ||
          log "CONFIGURE FAILED: $config (configure-$config.log)"
      fi
      ;;
    ubsan_gcc14)
      profile=nightly_ubsan
      # configured here the first time, like release_gcc14. With the
      # instrumentation GCC reports -Wconversion in a few places it does
      # not report otherwise (the checks widen intermediate values), and
      # the project builds with -Werror, so those two warnings stay
      # warnings in this tree
      if [ ! -f "$build_dir/CMakeCache.txt" ]; then
        log "configuring $config"
        ubsan_flags="-fsanitize=undefined,float-divide-by-zero,float-cast-overflow -fno-omit-frame-pointer -Wno-error=conversion -Wno-error=sign-conversion"
        cmake -S "$SRC" -B "$build_dir" --preset debug_gcc14 \
          -DWITH_PROPERTY_TESTS=ON \
          "-DCMAKE_C_FLAGS=$ubsan_flags" "-DCMAKE_CXX_FLAGS=$ubsan_flags" \
          "-DCMAKE_EXE_LINKER_FLAGS=$ubsan_flags" \
          "-DCMAKE_SHARED_LINKER_FLAGS=$ubsan_flags" \
          > "$out/configure-$config.log" 2>&1 ||
          log "CONFIGURE FAILED: $config (configure-$config.log)"
      fi
      export UBSAN_OPTIONS="print_stacktrace=1:halt_on_error=0"
      unit_env=("UBSAN_OPTIONS=$UBSAN_OPTIONS:log_path=$out/ubsan-unit")
      ;;
    debug_gcc14) profile=nightly_debug ;;
    asan_gcc14)  profile=nightly_asan ;;
    tsan_gcc14)
      profile=nightly_tsan
      targets=(--target storage_property_test)
      run_prefix=(setarch "$(uname -m)" -R)
      # suppress ThreadSanitizer's false races inside the AWS SDK's own
      # threads (see tsan.supp); our code is still checked
      export TSAN_OPTIONS="halt_on_error=0 suppressions=$NIGHTLY/tsan.supp"
      ;;
  esac

  use_ccache "$build_dir"
  log "building $config"
  if ! cmake --build "$build_dir" --parallel "$BUILD_JOBS" "${targets[@]}" \
      > "$out/build-$config.log" 2>&1; then
    log "BUILD FAILED: $config"
    results+=("BUILD FAILED  $config  (build-$config.log)")
    record "$config" "" "build" "build-failed" "" "see build-$config.log" 0 \
      >> "$results_file"
    broken=$((broken + 1))
    build_failed[$config]=1
    continue
  fi

  if [ "$config" != tsan_gcc14 ]; then
    log "unit tests ($config)"
    unit_started=$(date +%s)
    if (cd "$build_dir" && env "${unit_env[@]}" ctest -E "_property_test$" \
        --output-on-failure --timeout 600 > "$out/unit-$config.log" 2>&1); then
      passed=$((passed + 1))
      record "$config" "ctest" "unit tests" "passed" "" "" \
        $(( $(date +%s) - unit_started )) >> "$results_file"
    else
      results+=("NEW FAILURE   $config  unit tests  (unit-$config.log)")
      new=$((new + 1))
      record "$config" "ctest" "unit tests" "new" "" "see unit-$config.log" \
        $(( $(date +%s) - unit_started )) >> "$results_file"
    fi
    if [ "$config" = ubsan_gcc14 ]; then
      # the unit tests' UndefinedBehaviorSanitizer reports, one file per
      # process that had any (log_path)
      ubsan_unit_log=$out/unit-$config-reports.log
      cat "$out"/ubsan-unit.* > "$ubsan_unit_log" 2> /dev/null
      rm -f "$out"/ubsan-unit.*
      ubsan_reports=$(grep -c "runtime error:" "$ubsan_unit_log")
      ticket=${known[$config:unit_tests]:-}
      if [ "$ubsan_reports" -eq 0 ]; then
        rm -f "$ubsan_unit_log"
        if [ -n "$ticket" ]; then
          unexpected_pass=$((unexpected_pass + 1))
          results+=("KNOWN PASSED  $config  unit_tests  ($ticket; fixed, or not hit tonight?)")
          record "$config" "ctest" "unit_tests" "known-passed" "$ticket" "" 0 \
            >> "$results_file"
        fi
      else
        reason="$ubsan_reports UndefinedBehaviorSanitizer reports: $(grep -m1 -oE "[^/ ]+:[0-9]+:[0-9]+: runtime error: .{0,100}" "$ubsan_unit_log")"
        if [ -n "$ticket" ]; then
          known_failed=$((known_failed + 1))
          results+=("known         $config  unit_tests  ($ticket)")
          record "$config" "ctest" "unit_tests" "known" "$ticket" "$reason" 0 \
            >> "$results_file"
        else
          new=$((new + 1))
          results+=("NEW FAILURE   $config  unit_tests  $reason  ($(basename "$ubsan_unit_log"))")
          record "$config" "ctest" "unit_tests" "new" "" "$reason" 0 \
            >> "$results_file"
        fi
      fi
    fi
    mapfile -t property_tests < <(find "$build_dir/tests" -maxdepth 1 \
      -name "*_property_test" -type f -perm -u+x | sort)
  else
    property_tests=("$build_dir/tests/storage_property_test")
  fi

  # hegel.toml is found in the working directory or an ancestor
  work=$out/work-$config
  mkdir -p "$work"
  status_dir=$out/status-$config
  rm -rf "$status_dir"
  mkdir -p "$status_dir"
  jobs=$JOBS
  [ "$config" = tsan_gcc14 ] && jobs=$TSAN_JOBS

  # share failing inputs between the builds: before its run, this build's
  # Hegel database (hegel.toml) gets every input another build has saved,
  # copied without overwriting, so a bug one build found is replayed first in
  # all of them. One shared database would not do: Hegel drops a saved input
  # that no longer fails, so a build that cannot hit it (an assertion compiled
  # out of release) would delete it for the build that found it
  database=$NIGHTLY/hegel-db/$config
  mkdir -p "$database"
  saved_before=$(find "$database" -type f | wc -l)
  for other in "$NIGHTLY"/hegel-db/*/; do
    [ "${other%/}" = "$database" ] && continue
    cp -r --update=none "$other". "$database"/
  done
  log "hegel database of $config: $saved_before saved input(s)," \
    "$(( $(find "$database" -type f | wc -l) - saved_before )) taken from" \
    "the other builds"

  # collect every (program, binary, test case) task for this config
  case_tasks=()
  for binary in "${property_tests[@]}"; do
    program=$(basename "$binary")
    mapfile -t test_cases < <("${run_prefix[@]}" "$binary" --list_content 2>&1 |
      sed -n 's/^ *\([A-Za-z0-9_]*\)\*$/\1/p')
    if [ ${#test_cases[@]} -eq 0 ]; then
      log "NO TEST CASES: $config $program"
      results+=("NO TEST CASES $config  $program  (the program lists no test cases)")
      record "$config" "$program" "" "no-test-cases" "" \
        "the program lists no test cases" 0 >> "$results_file"
      broken=$((broken + 1))
      continue
    fi
    for test_case in "${test_cases[@]}"; do
      case_tasks+=("$program|$binary|$test_case")
    done
  done

  # split out the cases that touch the S3 backend: the AWS SDK is unreliable
  # (heap-use-after-free, races) when several of its clients hit the same
  # server at once, so those run one at a time while the rest run in parallel
  parallel_tasks=()
  serial_tasks=()
  for task in "${case_tasks[@]}"; do
    IFS='|' read -r program binary test_case <<< "$task"
    if [[ "$test_case" == *OnS3 || "$test_case" == S3Storage* ]]; then
      serial_tasks+=("$task")
    else
      parallel_tasks+=("$task")
    fi
  done

  # non-S3 cases, up to 'jobs' at a time (each writes its own status files)
  running=0
  for task in "${parallel_tasks[@]}"; do
    IFS='|' read -r program binary test_case <<< "$task"
    log "$config $program/$test_case"
    run_case "$program" "$binary" "$test_case" &
    running=$((running + 1))
    if [ "$running" -ge "$jobs" ]; then
      wait -n
      running=$((running - 1))
    fi
  done
  wait

  # S3 cases, one at a time
  for task in "${serial_tasks[@]}"; do
    IFS='|' read -r program binary test_case <<< "$task"
    log "$config $program/$test_case (serial S3)"
    run_case "$program" "$binary" "$test_case"
  done

  # aggregate the per-case outcomes for this config
  for status_file in "$status_dir"/*.status; do
    [ -e "$status_file" ] || continue
    base=${status_file%.status}
    status=$(cat "$status_file")
    cat "$base.json" >> "$results_file"
    case $status in
      passed) passed=$((passed + 1)) ;;
      known-passed)
        unexpected_pass=$((unexpected_pass + 1))
        passed=$((passed + 1))
        results+=("$(cat "$base.line")")
        ;;
      known)
        known_failed=$((known_failed + 1))
        results+=("$(cat "$base.line")")
        ;;
      new)
        new=$((new + 1))
        results+=("$(cat "$base.line")")
        ;;
    esac
  done
  log "$config done in $(( ($(date +%s) - config_started) / 60 )) min"
done

debug_binsrv=$WS/percona-binlog-server-build-debug_gcc14/binlog_server
asan_binsrv=$WS/percona-binlog-server-build-asan_gcc14/binlog_server
release_binsrv=$WS/percona-binlog-server-build-release_gcc14/binlog_server

# the binlog_streaming MTR suite with the debug build, one MySQL version at a
# time (each run is already parallel)
if want mtr; then
  if [ -n "${build_failed[debug_gcc14]:-}" ]; then
    log "MTR stage skipped: the debug build failed"
  else
    for entry in $MTR_DISTS; do
      series=${entry%%:*}
      stage_started=$(date +%s)
      log "MTR suite on MySQL $series"
      python3 "$NIGHTLY/nightly_stages.py" mtr --dist "$WS/dist/${entry#*:}" \
        --series "$series" --binsrv "$debug_binsrv" \
        --known "$NIGHTLY/mtr_known_failures.txt" --results "$stage_results" \
        --lines "$stage_lines" --out "$out" \
        --vardir "$WS/mtr-var-nightly-$series" \
        --build-thread "$MTR_BUILD_THREAD" --parallel "$MTR_PARALLEL" \
        >> "$out/nightly.log" 2>&1
      tally_stage $? "mtr-$series" binlog_streaming
      log "MTR suite on MySQL $series done in $(( ($(date +%s) - stage_started) / 60 )) min"
    done
  fi
fi

rotation=()
# black-box QA harnesses from extra/qa (one MySQL version); workdirs are kept
# short because the mysqld socket path is limited to 107 characters
qa_series=${QA_DIST%%:*}
qa_args=(--dist "$WS/dist/${QA_DIST#*:}" --series "$qa_series"
  --known "$NIGHTLY/qa_known_failures.txt" --results "$stage_results"
  --lines "$stage_lines" --out "$out" --qa-dir "$SRC/extra/qa")
# qa_run <harness> <name> [--config <build label>] <harness options>...
qa_run() {
  local harness=$1 name=$2 label="qa-$qa_series"; shift 2
  [ "${1:-}" = --config ] && label=$2
  log "QA harness $name"
  python3 "$NIGHTLY/nightly_stages.py" qa "${qa_args[@]}" \
    --harness "$harness" "$@" >> "$out/nightly.log" 2>&1
  tally_stage $? "$label" "$harness"
}
if want qa; then
  if [ -n "${build_failed[debug_gcc14]:-}" ]; then
    log "QA harnesses on the debug build skipped: the debug build failed"
  else
    qa_run pull_replica_test pull_replica_test \
      --binsrv "$debug_binsrv" --workdir "$out/qa/pr" --port "$QA_PORT" \
      --timeout 900
    qa_run query_race_test query_race_test \
      --binsrv "$debug_binsrv" --workdir "$out/qa/qr" \
      --port $((QA_PORT + 30)) --runs "$QA_RUNS" --timeout 1200
    qa_run pull_heartbeat_test pull_heartbeat_test \
      --binsrv "$debug_binsrv" --workdir "$out/qa/hb" \
      --port $((QA_PORT + 120)) --timeout 900
    qa_run pull_tls_test pull_tls_test \
      --binsrv "$debug_binsrv" --workdir "$out/qa/tls" \
      --port $((QA_PORT + 190)) --timeout 1200
    qa_run pull_gtid_test pull_gtid_test \
      --binsrv "$debug_binsrv" --workdir "$out/qa/gtid" \
      --port $((QA_PORT + 230)) --mode gtid --timeout 1200
    qa_run pull_gtid_set_test pull_gtid_set_test \
      --binsrv "$debug_binsrv" --workdir "$out/qa/gtid-set" \
      --port $((QA_PORT + 250)) --mode gtid --timeout 1200
    # with the fault cases: failed writes, renames and removals in the
    # telemetry directory (fsfault, a debug build without ASan)
    qa_run telemetry_test telemetry_test \
      --binsrv "$debug_binsrv" --workdir "$out/qa/telemetry" \
      --fsfault-lib "$WS/qa/fsfault/libfsfault.so" \
      --port $((QA_PORT + 270)) --timeout 1800
    # the configuration file against README.md (options, units, rules,
    # samples; 'list' and a 'fetch' to a closed port, no MySQL, about 2 min)
    qa_run config_contract_test config_contract_test \
      --binsrv "$debug_binsrv" --workdir "$out/qa/config-contract" \
      --port $((QA_PORT + 1420)) --timeout 600
    # a storage of the previous release taken over by this build; the
    # release is built once by hand (see extra/qa/README.md)
    if [ -x "$OLD_BINSRV" ]; then
      for mode in position gtid; do
        qa_run upgrade_test "upgrade_test ($mode)" \
          --binsrv "$debug_binsrv" --old-binsrv "$OLD_BINSRV" \
          --workdir "$out/qa/upgrade-$mode" --mode "$mode" \
          --s3-bucket-dir "$S3_BUCKET_DIR" \
          --port $((QA_PORT + 290)) --timeout 900
      done
    else
      log "upgrade_test skipped: no release binary at $OLD_BINSRV"
    fi
    # a replica of pull must end with the source's data for every kind of
    # workload (column types, row images, partial JSON, compression,
    # statement format, DDL, XA, large events, savepoints, charsets)
    for mode in gtid position; do
      qa_run pull_variety_test "pull_variety_test ($mode)" \
        --binsrv "$debug_binsrv" --workdir "$out/qa/variety-$mode" \
        --mode "$mode" --port $((QA_PORT + 310)) --timeout 1500
    done
    # the same served from an encrypted storage on S3
    qa_run pull_variety_test "pull_variety_test (gtid, encrypted, S3)" \
      --binsrv "$debug_binsrv" --workdir "$out/qa/variety-gtid-es3" \
      --mode gtid --encrypted --storage s3 \
      --s3-bucket-dir "$S3_BUCKET_DIR" \
      --port $((QA_PORT + 310)) --timeout 1500
    # ... and from a storage in rewrite mode (the replay replica positions
    # by the rewritten binlog names)
    qa_run pull_variety_test "pull_variety_test (gtid, rewrite)" \
      --binsrv "$debug_binsrv" --workdir "$out/qa/variety-gtid-rewrite" \
      --mode gtid --rewrite --port $((QA_PORT + 310)) --timeout 1500
    # network faults between pull and a MySQL replica (Toxiproxy outlives
    # the nightly: it must not hold the run lock)
    [ -x "$WS/qa/start_toxiproxy.sh" ] &&
      "$WS/qa/start_toxiproxy.sh" 9>&- >> "$out/nightly.log" 2>&1
    for mode in gtid position; do
      qa_run pull_replica_fault_test "pull_replica_fault_test ($mode)" \
        --binsrv "$debug_binsrv" --workdir "$out/qa/replica-fault-$mode" \
        --mode "$mode" --port $((QA_PORT + 330)) --timeout 1500
    done
    # a replica of pull across restarts (SIGTERM / SIGKILL) of pull
    for mode in gtid position; do
      qa_run pull_restart_test "pull_restart_test ($mode)" \
        --binsrv "$debug_binsrv" --workdir "$out/qa/restart-$mode" \
        --mode "$mode" --port $((QA_PORT + 350)) --timeout 1500
    done
  fi
  # the crash/resume test runs against the ASan build to catch memory errors
  if [ -n "${build_failed[asan_gcc14]:-}" ]; then
    log "fetch_crash_test skipped: the ASan build failed"
  else
    for mode in gtid position; do
      qa_run fetch_crash_test "fetch_crash_test ($mode)" \
        --binsrv "$asan_binsrv" --workdir "$out/qa/fc-$mode" \
        --port $((QA_PORT + 10)) --mode "$mode" --examples "$QA_EXAMPLES" \
        --steps "$QA_STEPS" --timeout 1800
    done
    # the same on S3 storage (cases <mode>/s3): reaches the S3 backend's
    # crash recovery, which nothing else exercises end to end
    for mode in gtid position; do
      qa_run fetch_crash_test "fetch_crash_test ($mode, S3 storage)" \
        --binsrv "$asan_binsrv" --workdir "$out/qa/fs-$mode" \
        --port $((QA_PORT + 60)) --mode "$mode" --examples "$QA_S3_EXAMPLES" \
        --steps "$QA_STEPS" --storage s3 --s3-bucket-dir "$S3_BUCKET_DIR" \
        --timeout 1200
    done
  fi
fi
if want qa || want rotation; then
  # tonight's share of the heavier harnesses
  for entry in $QA_ROTATION; do
    entry_day=${entry%%:*}
    case ",$QA_ROTATION_DAY," in
      *,all,*|*",$entry_day,"*) rotation+=("${entry#*:}") ;;
    esac
  done
  log "QA rotation for day $QA_ROTATION_DAY: ${rotation[*]:-nothing}"
  for entry in "${rotation[@]}"; do
    harness=${entry%%/*}
    mode=${entry#*/}
    # the build each one uses: ASan to catch memory errors, but the debug
    # build under the fsfault LD_PRELOAD shim (ASan must come first in the
    # library list)
    build=asan_gcc14
    binsrv=$asan_binsrv
    # the soak test watches pull's memory: ASan's quarantine would hide
    # the trend, so it uses the debug build too
    # the other MySQL versions run the harnesses of the 8.4 stage, which
    # use the debug build
    # the security harnesses measure pull's descriptors and memory, which
    # ASan's shadow memory and quarantine would distort
    if [ "$harness" = disk_fault_sweep ] || [ "$harness" = pull_soak_test ] ||
        [ "$harness" = pull_versions ] ||
        [ "$harness" = listener_exhaustion_test ] ||
        [ "$harness" = file_security_test ] ||
        [ "$harness" = hostile_source_test ] ||
        [ "$harness" = secrets_exposure_test ] ||
        [ "$harness" = upstream_tls_test ] ||
        [ "$harness" = listener_replica_dos_test ] ||
        [ "$harness" = metadata_tamper_test ] ||
        [ "$harness" = listener_login_test ] ||
        [ "$harness" = listener_command_fuzz_test ] ||
        [ "$harness" = tls_config_test ] ||
        [ "$harness" = replica_tamper_test ] ||
        [ "$harness" = final_flush_test ] ||
        [ "$harness" = s3_upload_tamper_test ] ||
        [ "$harness" = listener_command_fuzz_test_tls ] ||
        [ "$harness" = checkpoint_loss_test ] ||
        [ "$harness" = rewrite_attack_test ] ||
        [ "$harness" = hostile_source_pull_test ] ||
        [ "$harness" = hostile_source_pull_test_rewrite ] ||
        [ "$harness" = purge_search_tamper_test ] ||
        [ "$harness" = truncated_transaction_test ] ||
        [ "$harness" = truncated_transaction_test_rewrite ] ||
        [ "$harness" = damaged_binlog_consumers_test ] ||
        [ "$harness" = keyring_test ] ||
        [ "$harness" = resource_exhaustion_test ] ||
        [ "$harness" = stuck_storage_recovery_test ] ||
        [ "$harness" = pull_two_sided_attack_test ] ||
        [ "$harness" = hostile_source_pull_test_s3 ] ||
        [ "$harness" = truncated_transaction_test_s3 ] ||
        [ "$harness" = purge_search_tamper_test_s3 ] ||
        [ "$harness" = log_hygiene_test ] ||
        [ "$harness" = clock_test ] ||
        [ "$harness" = source_reply_test ] ||
        [ "$harness" = shadow_test ] ||
        [ "$harness" = group_replication_test ] ||
        [ "$harness" = pull_replica_test_mts ] ||
        [ "$harness" = source_change_test_gtid_mode ] ||
        [ "$harness" = tla_models_test ] ||
        [ "$harness" = backup_restore_test ] ||
        [ "$harness" = kill_point_test ] ||
        [ "$harness" = restart_churn_test ] ||
        [ "$harness" = checksum_change_test ] ||
        [ "$harness" = pull_reconnect_test ]; then
      build=debug_gcc14
      binsrv=$debug_binsrv
    fi
    if [ -n "${build_failed[$build]:-}" ]; then
      log "$harness ($mode) skipped: the $build build failed"
      continue
    fi
    stage_started=$(date +%s)
    common=(--binsrv "$binsrv" --mode "$mode")
    case $harness in
      s3_fault_sweep)
        qa_run s3_fault_sweep "s3_fault_sweep ($mode)" "${common[@]}" \
          --workdir "$out/qa/s3s-$mode" --port $((QA_PORT + 70)) \
          --s3-proxy-port $((QA_PORT + 75)) --s3-bucket-dir "$S3_BUCKET_DIR" \
          --timeout 3000 ;;
      disk_fault_sweep)
        qa_run disk_fault_sweep "disk_fault_sweep ($mode)" "${common[@]}" \
          --workdir "$out/qa/ds-$mode" --port $((QA_PORT + 80)) \
          --fsfault-lib "$WS/qa/fsfault/libfsfault.so" --timeout 3000 ;;
      network_fault_test)
        # Toxiproxy outlives the nightly: it must not hold the run lock
        [ -x "$WS/qa/start_toxiproxy.sh" ] &&
          "$WS/qa/start_toxiproxy.sh" 9>&- >> "$out/nightly.log" 2>&1
        qa_run network_fault_test "network_fault_test ($mode)" \
          "${common[@]}" --workdir "$out/qa/net-$mode" \
          --port $((QA_PORT + 90)) --timeout 3000 ;;
      listener_fuzz_test)
        # a new seed every day of the year; the command in a failure's log
        # replays it
        qa_run listener_fuzz_test "listener_fuzz_test ($mode)" \
          "${common[@]}" --workdir "$out/qa/lf-$mode" \
          --port $((QA_PORT + 100)) --connections "$QA_FUZZ_CONNECTIONS" \
          --seed "$((10#$(date -u +%j)))" --timeout 1500 ;;
      source_change_test)
        qa_run source_change_test "source_change_test ($mode)" \
          "${common[@]}" --workdir "$out/qa/sc-$mode" \
          --port $((QA_PORT + 110)) --timeout 1500 ;;
      large_binlog_test)
        # binlogs and transactions past 4 GiB; about 20 GB of disk while it
        # runs, removed at the end
        qa_run large_binlog_test "large_binlog_test ($mode)" \
          "${common[@]}" --workdir "$out/qa/lb-$mode" \
          --port $((QA_PORT + 140)) --timeout 5400 ;;
      large_binlog_test_s3)
        # the 4.5 GB binlog on S3 storage, with a counting proxy checking
        # that no PUT exceeds the 5 GiB AWS limit; about 30 GB of disk
        qa_run large_binlog_test "large_binlog_test ($mode, S3 storage)" \
          "${common[@]}" --workdir "$out/qa/lbs-$mode" \
          --port $((QA_PORT + 160)) --storage s3 \
          --s3-proxy-port $((QA_PORT + 165)) --s3-bucket-dir "$S3_BUCKET_DIR" \
          --timeout 5400 ;;
      pull_load_test)
        # 30 mysqlbinlog clients and 2 replicas of pull under load, one
        # reader frozen, then SIGTERM with everyone connected
        qa_run pull_load_test "pull_load_test ($mode)" \
          "${common[@]}" --workdir "$out/qa/pl-$mode" \
          --port $((QA_PORT + 150)) --timeout 1800 ;;
      pull_soak_test)
        # pull for QA_SOAK_SECONDS under churn: memory, descriptors,
        # threads and log growth, exact copies at the end
        qa_run pull_soak_test "pull_soak_test ($mode)" \
          "${common[@]}" --workdir "$out/qa/ps-$mode" \
          --port $((QA_PORT + 170)) --duration "$QA_SOAK_SECONDS" \
          --timeout $((QA_SOAK_SECONDS + 3600)) ;;
      pull_versions)
        # the replica harnesses of the nightly stage on another MySQL
        # version ('mode' is the series of MTR_DISTS or a label of
        # PS_DISTS), recorded as qa-<series> / qa-<label>
        label=$mode
        series=$mode
        dist=
        for entry_dist in $MTR_DISTS; do
          [ "${entry_dist%%:*}" = "$label" ] && dist=${entry_dist#*:}
        done
        for entry_dist in $PS_DISTS; do
          if [ "${entry_dist%%:*}" = "$label" ]; then
            entry_dist=${entry_dist#*:}
            series=${entry_dist%%:*}
            dist=${entry_dist#*:}
          fi
        done
        if [ -z "$dist" ] || [ ! -d "$WS/dist/$dist" ]; then
          log "pull_versions ($label) skipped: no distribution"
        else
          version=(--config "qa-$label" --dist "$WS/dist/$dist"
                   --series "$series" --binsrv "$binsrv")
          [ -x "$WS/qa/start_toxiproxy.sh" ] &&
            "$WS/qa/start_toxiproxy.sh" 9>&- >> "$out/nightly.log" 2>&1
          for version_mode in gtid position; do
            [ -x "$OLD_BINSRV" ] &&
              qa_run upgrade_test "upgrade_test ($label, $version_mode)" \
                "${version[@]}" --old-binsrv "$OLD_BINSRV" \
                --s3-bucket-dir "$S3_BUCKET_DIR" \
                --workdir "$out/qa/v$label-upgrade-$version_mode" \
                --mode "$version_mode" --port $((QA_PORT + 370)) --timeout 900
            qa_run pull_variety_test \
              "pull_variety_test ($label, $version_mode)" "${version[@]}" \
              --workdir "$out/qa/v$label-variety-$version_mode" \
              --mode "$version_mode" --port $((QA_PORT + 390)) --timeout 1500
            qa_run pull_restart_test \
              "pull_restart_test ($label, $version_mode)" "${version[@]}" \
              --workdir "$out/qa/v$label-restart-$version_mode" \
              --mode "$version_mode" --port $((QA_PORT + 410)) --timeout 1500
          done
          qa_run pull_replica_fault_test \
            "pull_replica_fault_test ($label, gtid)" "${version[@]}" \
            --workdir "$out/qa/v$label-replica-fault-gtid" --mode gtid \
            --port $((QA_PORT + 430)) --timeout 1500
        fi ;;
      listener_exhaustion_test)
        # clients that never log in: an idle flood past pull's descriptor
        # limit, oversized frame headers, slowly fed frames (about 2 min)
        qa_run listener_exhaustion_test "listener_exhaustion_test ($mode)" \
          "${common[@]}" --workdir "$out/qa/lx-$mode" \
          --port $((QA_PORT + 450)) --timeout 900 ;;
      file_security_test)
        # storage file modes under umask 022 / 000, symlinks planted in
        # the storage and the telemetry directory, and the S3 backend's
        # local buffer (about 4 min)
        qa_run file_security_test "file_security_test ($mode)" \
          "${common[@]}" --workdir "$out/qa/fs-$mode" \
          --s3-bucket-dir "$S3_BUCKET_DIR" \
          --port $((QA_PORT + 470)) --timeout 900 ;;
      hostile_source_test)
        # a proxy renames the next binlog in the source's ROTATE events
        # (NUL byte, newline, '..', oversized, the current name, a lower
        # sequence number); uses ports +3 to +13
        qa_run hostile_source_test "hostile_source_test ($mode)" \
          "${common[@]}" --workdir "$out/qa/hs-$mode" \
          --port $((QA_PORT + 490)) --timeout 900 ;;
      secrets_exposure_test)
        # every operation at log level trace with distinctive secrets,
        # searched for in the log, output and telemetry
        qa_run secrets_exposure_test "secrets_exposure_test ($mode)" \
          "${common[@]}" --workdir "$out/qa/se-$mode" \
          --port $((QA_PORT + 510)) --timeout 900 ;;
      upstream_tls_test)
        # a man in the middle with attacker certificates, or stripping TLS,
        # against each connection.ssl.mode; uses ports +10 to +30
        qa_run upstream_tls_test "upstream_tls_test ($mode)" \
          "${common[@]}" --workdir "$out/qa/ut-$mode" \
          --port $((QA_PORT + 530)) --timeout 900 ;;
      listener_replica_dos_test)
        # logged-in replicas: a huge GTID set, many dumps, stalled readers,
        # timing an ordinary client meanwhile (about 30 MB stored)
        qa_run listener_replica_dos_test "listener_replica_dos_test ($mode)" \
          "${common[@]}" --workdir "$out/qa/rd-$mode" \
          --port $((QA_PORT + 570)) --timeout 1500 ;;
      metadata_tamper_test)
        # the metadata of an encrypted storage edited between two fetch
        # runs, one member at a time: the encryption record, sizes, GTID
        # sets, the index, metadata.json, stray binlog files (85 cases,
        # about 4 min; 87 in GTID
        # mode, about 9 min: a rewrite-mode storage, served by pull for its
        # plaintext)
        qa_run metadata_tamper_test "metadata_tamper_test ($mode)" \
          "${common[@]}" --workdir "$out/qa/mt-$mode" \
          --port $((QA_PORT + 590)) --timeout 1500 ;;
      listener_login_test)
        # logins: the first reply by user name, the rate of wrong guesses,
        # the RSA exchange, plain passwords and odd greetings, then very
        # long SET statements from a logged-in client (about 7 min)
        qa_run listener_login_test "listener_login_test ($mode)" \
          "${common[@]}" --workdir "$out/qa/ll-$mode" \
          --port $((QA_PORT + 610)) --timeout 1500 ;;
      listener_command_fuzz_test)
        # what a logged-in client can send: every command with malformed
        # bodies, a 16 MB statement, tiny heartbeat periods, 300 random
        # connections, then the long runs of ticket 72 (PBS-140) (about 4 min)
        qa_run listener_command_fuzz_test \
          "listener_command_fuzz_test ($mode)" \
          "${common[@]}" --workdir "$out/qa/lc-$mode" \
          --port $((QA_PORT + 630)) --timeout 1500 ;;
      tls_config_test)
        # the listener's TLS versions and cipher suites, and connection.ssl
        # / connection.tls towards a TLS source: client certificates, CA,
        # CRL, ciphers, versions; uses ports +0 to +45 (about 5 min)
        qa_run tls_config_test "tls_config_test ($mode)" \
          "${common[@]}" --workdir "$out/qa/tc-$mode" \
          --port $((QA_PORT + 650)) --timeout 1500 ;;
      replica_tamper_test)
        # a MySQL replica of pull after the stored binlogs were changed
        # without the key: a forged row, a plaintext swap, a doubled preamble (about 4 min)
        qa_run replica_tamper_test "replica_tamper_test ($mode)" \
          "${common[@]}" --workdir "$out/qa/rt-$mode" \
          --port $((QA_PORT + 700)) --timeout 900 ;;
      final_flush_test)
        # ENOSPC / EIO on what fetch's final flush does (the fsfault
        # LD_PRELOAD, so the debug build): is the failure reported?
        qa_run final_flush_test "final_flush_test ($mode)" "${common[@]}" \
          --workdir "$out/qa/ff-$mode" --port $((QA_PORT + 720)) \
          --fsfault-lib "$WS/qa/fsfault/libfsfault.so" --timeout 900 ;;
      s3_upload_tamper_test)
        # a proxy on the path of an http:// S3 endpoint changes a binlog
        # upload, a metadata upload and a download; uses port +1 (1 min)
        qa_run s3_upload_tamper_test "s3_upload_tamper_test ($mode)" \
          "${common[@]}" --workdir "$out/qa/su-$mode" \
          --s3-bucket-dir "$S3_BUCKET_DIR" \
          --port $((QA_PORT + 740)) --timeout 900 ;;
      listener_command_fuzz_test_tls)
        # listener_command_fuzz_test with every login and command inside
        # TLS, plus five TLS-only cases (cases '<mode>/<case>/tls', 5 min)
        qa_run listener_command_fuzz_test \
          "listener_command_fuzz_test ($mode, TLS)" \
          "${common[@]}" --workdir "$out/qa/lct-$mode" --tls \
          --port $((QA_PORT + 760)) --timeout 1500 ;;
      checkpoint_loss_test)
        # pull and fetch killed under a steady workload at each checkpoint
        # setting: what is not recorded, and does the next start recover
        # (file storage; uses ports +0 to +9, about 5 min)
        qa_run checkpoint_loss_test "checkpoint_loss_test ($mode)" \
          "${common[@]}" --workdir "$out/qa/cl-$mode" \
          --port $((QA_PORT + 780)) --timeout 1500 ;;
      rewrite_attack_test)
        # GTID mode with replication.rewrite: a hostile source, edits of
        # the stored metadata, kills; judged by the stored GTID stream and
        # a replica of pull (52 cases, about 8 min)
        qa_run rewrite_attack_test "rewrite_attack_test ($mode)" \
          "${common[@]}" --workdir "$out/qa/rw-$mode" \
          --port $((QA_PORT + 800)) --timeout 1500 ;;
      hostile_source_pull_test | hostile_source_pull_test_rewrite)
        # the man-in-the-middle attacks against a running pull with a
        # replica and a mysqlbinlog client connected; uses ports +0 to +22
        # (5 min, 9 min with rewrite: cases '<mode>/<case>/rewrite')
        rewrite_option=()
        [ "$harness" = hostile_source_pull_test_rewrite ] &&
          rewrite_option=(--rewrite)
        qa_run hostile_source_pull_test "$harness ($mode)" \
          "${common[@]}" --workdir "$out/qa/hp-$mode${rewrite_option:+-rw}" \
          "${rewrite_option[@]}" \
          --port $((QA_PORT + 820)) --timeout 1500 ;;
      purge_search_tamper_test)
        # purge_binlogs and the search commands after edits of the stored
        # metadata and index, on a plain and an encrypted storage (2 min)
        qa_run purge_search_tamper_test "purge_search_tamper_test ($mode)" \
          "${common[@]}" --workdir "$out/qa/ps-$mode" \
          --port $((QA_PORT + 860)) --timeout 900 ;;
      truncated_transaction_test | truncated_transaction_test_rewrite)
        # a transaction_length lowered on the way, ordinary faults in the
        # middle of a transaction, and what the next run does (3 to 5 min;
        # with rewrite: cases '<mode>/<case>/rewrite')
        rewrite_option=()
        [ "$harness" = truncated_transaction_test_rewrite ] &&
          rewrite_option=(--rewrite)
        qa_run truncated_transaction_test "$harness ($mode)" \
          "${common[@]}" --workdir "$out/qa/tt-$mode${rewrite_option:+-rw}" \
          "${rewrite_option[@]}" \
          --port $((QA_PORT + 900)) --timeout 1500 ;;
      damaged_binlog_consumers_test)
        # mysqlbinlog, replays and replicas reading the binlogs the attack
        # tests leave behind (3 min in position mode, 11 min in gtid mode)
        qa_run damaged_binlog_consumers_test \
          "damaged_binlog_consumers_test ($mode)" \
          "${common[@]}" --workdir "$out/qa/dc-$mode" \
          --port $((QA_PORT + 940)) --timeout 1700 ;;
      keyring_test)
        # the keyring file edited or swapped, KEK rotation, key and IV
        # uniqueness, key material in the process (about 4 min)
        qa_run keyring_test "keyring_test ($mode)" \
          "${common[@]}" --workdir "$out/qa/kr-$mode" \
          --port $((QA_PORT + 980)) --timeout 1200 ;;
      resource_exhaustion_test)
        # memory and disk a source can make fetch / pull use; every
        # binlog_server runs under an address-space cap, about 1.3 GB of
        # disk while it runs (5 min position, 9 min gtid)
        qa_run resource_exhaustion_test "resource_exhaustion_test ($mode)" \
          "${common[@]}" --workdir "$out/qa/re-$mode" \
          --port $((QA_PORT + 1040)) --timeout 1700 ;;
      log_hygiene_test)
        # what pull logs at info level (PBS-118) and what a logged-in
        # client can make it log: per-event lines, idle EOF lines, log
        # injection, flooding (6 min debug, 9 min ASan)
        qa_run log_hygiene_test "log_hygiene_test ($mode)" \
          "${common[@]}" --workdir "$out/qa/lh-$mode" \
          --port $((QA_PORT + 1360)) --timeout 1500 ;;
      source_reply_test)
        # odd answers from the source to the queries fetch sends before the
        # binlog dump, through a proxy that answers them itself (10 s)
        qa_run source_reply_test "source_reply_test ($mode)" \
          "${common[@]}" --workdir "$out/qa/sr-$mode" \
          --port $((QA_PORT + 1400)) --timeout 900 ;;
      shadow_test)
        # source, pull and a client under the Shadow simulator (built with
        # extra/qa/shadow/build_shadow.sh into $WS/shadow): restart, crash
        # at a rotation, packet loss, a slow link, an idle hour, a cron fetch
        # over 3 hours, pull killed at 4 points of a rotation, a checkpoint
        # and a reconnect (plain and encrypted), MySQL replicas of pull
        # (crashed, lossy, three at once); a new seed (and so new kill
        # points) every day of the year; silent and half-open links, byte
        # cuts of pull's links to the source and S3 and of the listener's to
        # a replica, S3 faults, failover, fetch runs, two 6-hour soaks
        # (about 81 min)
        qa_run shadow_test "shadow_test ($mode)" \
          "${common[@]}" --workdir "$out/qa/sh-$mode" \
          --shadow "$SHADOW_BIN" --seed "$((10#$(date -u +%j)))" \
          --timeout 7200 ;;
      clock_test)
        # binlog_server under libfaketime (built from source into
        # $WS/clock/libfaketime): wall-clock jumps, a skewed clock, time
        # zones, a clock in 2100 / 2106 / 2300 (35 min position, 25 gtid)
        qa_run clock_test "clock_test ($mode)" \
          "${common[@]}" --workdir "$out/qa/ck-$mode" \
          --faketime-lib "$WS/clock/libfaketime/src/libfaketime.so.1" \
          --port $((QA_PORT + 1380)) --timeout 3600 ;;
      stuck_storage_recovery_test)
        # every stuck storage state and the repairs an operator would try
        # (4 min position, 9 min gtid)
        qa_run stuck_storage_recovery_test \
          "stuck_storage_recovery_test ($mode)" \
          "${common[@]}" --workdir "$out/qa/ss-$mode" \
          --port $((QA_PORT + 1100)) --timeout 1700 ;;
      pull_two_sided_attack_test)
        # a hostile source and hostile clients against one pull at the
        # same time (debug build; the ThreadSanitizer run is manual; 5 min)
        qa_run pull_two_sided_attack_test \
          "pull_two_sided_attack_test ($mode)" \
          "${common[@]}" --workdir "$out/qa/ts-$mode" \
          --port $((QA_PORT + 1160)) --timeout 1500 ;;
      hostile_source_pull_test_s3)
        # hostile_source_pull_test on the local S3 server, through its own
        # counting proxy (cases '<mode>/<case>/s3', 5 min)
        qa_run hostile_source_pull_test \
          "hostile_source_pull_test ($mode, S3 storage)" \
          "${common[@]}" --workdir "$out/qa/hps-$mode" --storage s3 \
          --s3-bucket-dir "$S3_BUCKET_DIR" \
          --port $((QA_PORT + 1220)) --timeout 1500 ;;
      truncated_transaction_test_s3)
        # truncated_transaction_test on the local S3 server (cases
        # '<mode>/<case>/s3', 5 min)
        qa_run truncated_transaction_test \
          "truncated_transaction_test ($mode, S3 storage)" \
          "${common[@]}" --workdir "$out/qa/tts-$mode" --storage s3 \
          --s3-bucket-dir "$S3_BUCKET_DIR" \
          --port $((QA_PORT + 1280)) --timeout 1500 ;;
      purge_search_tamper_test_s3)
        # purge_search_tamper_test on the local S3 server, with the S3-only
        # cases (cases '<mode>/<case>/s3', about 22 min)
        qa_run purge_search_tamper_test \
          "purge_search_tamper_test ($mode, S3 storage)" \
          "${common[@]}" --workdir "$out/qa/pss-$mode" --storage s3 \
          --s3-bucket-dir "$S3_BUCKET_DIR" \
          --port $((QA_PORT + 1340)) --timeout 2400 ;;
      gtid_text_oracle_test)
        # GTID set texts read by MySQL (GTID_SUBTRACT) and by PBS: '--mode
        # search' through search_by_gtid_set, 'metadata' through binlog
        # metadata read back by 'list' (cases '<mode>/<class>', 4 min)
        qa_run gtid_text_oracle_test "gtid_text_oracle_test ($mode)" \
          "${common[@]}" --workdir "$out/qa/gt-$mode" \
          --port $((QA_PORT + 1460)) --timeout 1500 ;;
      listener_differential_test|listener_differential_test_sgtid)
        # the same statements and dumps to pull's listener and to the MySQL
        # source; _sgtid: a position-mode PBS of a GTID source (cases
        # '<mode>/<case>/source-gtid'; 3-4 min)
        sgtid=()
        [ "$harness" = listener_differential_test_sgtid ] &&
          sgtid=(--source-gtid)
        qa_run listener_differential_test \
          "listener_differential_test ($mode${sgtid:+, GTID source})" \
          "${common[@]}" "${sgtid[@]}" --workdir "$out/qa/ld-$mode${sgtid:+-sgtid}" \
          --port $((QA_PORT + 1440)) --timeout 1500 ;;
      group_replication_test)
        # a Group Replication source: joins, failover, rejoin, repoint,
        # multi-primary (debug build; 9 min gtid, position stops at
        # ticket 30)
        qa_run group_replication_test "group_replication_test ($mode)" \
          "${common[@]}" --workdir "$out/qa/gr-$mode" \
          --port $((QA_PORT + 1480)) --timeout 2400 ;;
      event_variety_test)
        # event types a plain workload never writes (ROWS_QUERY, row
        # metadata FULL, LOAD DATA, INCIDENT, GIPK, user variables, ...)
        # stored byte for byte and resumed after kills (9 min)
        qa_run event_variety_test "event_variety_test ($mode)" \
          "${common[@]}" --workdir "$out/qa/ev-$mode" \
          --port $((QA_PORT + 1500)) --timeout 2400 ;;
      pull_replica_test_mts)
        # multi-threaded replicas of pull (WRITESET dependencies, ordered
        # and unordered commits; cases '<mode>/<config>', debug build,
        # about 10 min). The case directories carry the mode already; a
        # longer workdir puts the source's mysqld.sock of position/
        # mts4-unordered past the 107 characters a socket path may have
        qa_run pull_replica_test "pull_replica_test ($mode, MTS)" \
          "${common[@]}" --cases mts --workdir "$out/qa/mts" \
          --port $((QA_PORT + 1520)) --timeout 2400 ;;
      source_change_test_gtid_mode)
        # gtid_mode walked OFF..ON and back while pull runs (8 min)
        qa_run source_change_test "source_change_test ($mode, gtid_mode)" \
          "${common[@]}" --cases gtid_mode,gtid_mode_mixed \
          --workdir "$out/qa/scg-$mode" \
          --port $((QA_PORT + 1540)) --timeout 2400 ;;
      reader_after_source_crash_test)
        # the source killed right after a rotation, then mysqlbinlog and a
        # replica of pull from the first binlog (ticket 107; 2 min)
        qa_run reader_after_source_crash_test \
          "reader_after_source_crash_test ($mode)" \
          "${common[@]}" --workdir "$out/qa/rsc-$mode" \
          --port $((QA_PORT + 1560)) --timeout 900 ;;
      backup_restore_test)
        # a mysqldump backup and a clone restored, then the binlogs pull
        # stored replayed from their positions (storage files and the
        # listener, to a point and to the end); debug build, 8-10 min
        qa_run backup_restore_test "backup_restore_test ($mode)" \
          "${common[@]}" --workdir "$out/qa/br-$mode" \
          --port $((QA_PORT + 1580)) --timeout 2400 ;;
      kill_point_test)
        # pull killed by strace at the storage system calls the TLA+
        # models single out, then restarted (debug build, about 10 min)
        qa_run kill_point_test "kill_point_test ($mode)" \
          "${common[@]}" --workdir "$out/qa/kp-$mode" \
          --port $((QA_PORT + 1600)) --timeout 2400 ;;
      restart_churn_test)
        # pull restarted 200 times (SIGTERM / SIGKILL) under a light load:
        # since PBS-165 each start opens a binlog; replicas by GTID and by
        # position, list and purge_binlogs over the many binlogs (debug
        # build, about 25 min)
        qa_run restart_churn_test "restart_churn_test ($mode)" \
          "${common[@]}" --workdir "$out/qa/rc-$mode" \
          --port $((QA_PORT + 1620)) --timeout 3600 ;;
      checksum_change_test)
        # the source's binlog_checksum switched between CRC32 and NONE
        # while pull runs, with a replica of pull (debug build, about
        # 8 min per mode)
        qa_run checksum_change_test "checksum_change_test ($mode)" \
          "${common[@]}" --workdir "$out/qa/cks-$mode" \
          --port $((QA_PORT + 1640)) --timeout 1800 ;;
      pull_reconnect_test)
        # each source change (rotations, crash, reset, another server,
        # purge) made once during a reconnect inside one running pull and
        # once across a restart; the two must end the same way (debug
        # build, about 10 min per mode)
        qa_run pull_reconnect_test "pull_reconnect_test ($mode)" \
          "${common[@]}" --workdir "$out/qa/prc-$mode" \
          --port $((QA_PORT + 1660)) --timeout 1800 ;;
      tla_models_test)
        # the TLA+ models (extra/qa/tla) model-checked with TLC, and the
        # storage model checked against this build's recovery (no MySQL;
        # about 12 min)
        qa_run tla_models_test "tla_models_test" \
          "${common[@]}" --workdir "$out/qa/tla" \
          --java "$TLA_JAVA" --tla2tools "$TLA_TOOLS" --timeout 3000 ;;
      *) log "unknown QA_ROTATION harness $harness" ;;
    esac
    log "$harness ($mode) done in $(( ($(date +%s) - stage_started) / 60 )) min"
  done
fi
# the release stage's crash/resume run: release-only misbehaviour of the
# resume path (wrong state where debug would assert) under the same oracle
if want release; then
  if [ -n "${build_failed[release_gcc14]:-}" ]; then
    log "release fetch_crash_test skipped: the release build failed"
  else
    stage_started=$(date +%s)
    qa_run fetch_crash_test "fetch_crash_test (release, gtid)" \
      --config release_gcc14 --binsrv "$release_binsrv" \
      --workdir "$out/qa/fc-release" --port $((QA_PORT + 50)) --mode gtid \
      --examples "$RELEASE_QA_EXAMPLES" --steps "$QA_STEPS" --timeout 900
    log "release fetch_crash_test done in $(( ($(date +%s) - stage_started) / 60 )) min"
  fi
fi
# the fuzzing stage, last so that it has the machine to itself: the libFuzzer
# targets in their own Clang build (instrumented for libFuzzer, ASan and
# UBSan, with GCC's standard library so that the GCC-built dependencies of
# debug_gcc14 link), configured by the nightly the first time. Each distinct
# finding is a case of the build 'fuzz', compared with fuzz_known_failures.txt
if want fuzz; then
  fuzz_build=$WS/percona-binlog-server-build-fuzz_clang20
  stage_started=$(date +%s)
  if [ ! -f "$fuzz_build/CMakeCache.txt" ]; then
    log "configuring fuzz_clang20"
    fuzz_flags="-fsanitize=fuzzer-no-link,address,undefined -fno-sanitize-recover=undefined -fsanitize-ignorelist=$SRC/fuzz/ubsan_ignorelist.txt -fno-omit-frame-pointer -O1 -g"
    cmake -S "$SRC" -B "$fuzz_build" -DCMAKE_BUILD_TYPE=Debug \
      -DCMAKE_C_COMPILER=clang-20 -DCMAKE_CXX_COMPILER=clang++-20 \
      -DWITH_STDLIB_LIBCXX=OFF -DCPP_STANDARD=23 -DBUILD_TESTING=OFF \
      -DWITH_FUZZERS=ON -DS2N_USE_CRYPTO_SHARED_LIBS=ON \
      "-DCMAKE_PREFIX_PATH=$WS/aws-sdk-cpp-install-debug_gcc14;$WS/boost-install-debug_gcc14" \
      "-DCMAKE_C_FLAGS=$fuzz_flags" "-DCMAKE_CXX_FLAGS=$fuzz_flags" \
      "-DCMAKE_EXE_LINKER_FLAGS=-fsanitize=address,undefined" \
      > "$out/configure-fuzz_clang20.log" 2>&1 ||
      log "CONFIGURE FAILED: fuzz_clang20 (configure-fuzz_clang20.log)"
  fi
  use_ccache "$fuzz_build"
  log "building fuzz_clang20"
  # shellcheck disable=SC2086 # one --target per word
  if ! cmake --build "$fuzz_build" --parallel "$BUILD_JOBS" \
      $(printf -- '--target %s ' $FUZZ_TARGETS) \
      > "$out/build-fuzz_clang20.log" 2>&1; then
    log "BUILD FAILED: fuzz_clang20"
    results+=("BUILD FAILED  fuzz_clang20  (build-fuzz_clang20.log)")
    record fuzz_clang20 "" build build-failed "" \
      "see build-fuzz_clang20.log" 0 >> "$results_file"
    broken=$((broken + 1))
  else
    for target in $FUZZ_TARGETS; do
      corpus=$WS/fuzz/corpus/${target%_fuzzer}
      seeds=$WS/fuzz/seeds/${target%_fuzzer}
      mkdir -p "$corpus"
      if [ -z "$(ls -A "$corpus")" ] && [ -d "$seeds" ]; then
        cp -r "$seeds/." "$corpus/"
      fi
      log "fuzzing $target for ${FUZZ_SECONDS}s"
      python3 "$NIGHTLY/nightly_stages.py" fuzz --target "$target" \
        --binary "$fuzz_build/fuzz/$target" --corpus "$corpus" \
        --seconds "$FUZZ_SECONDS" --jobs "$FUZZ_JOBS" \
        --shrinkray "$SHRINKRAY" --shrink-seconds "$FUZZ_SHRINK_SECONDS" \
        --known "$NIGHTLY/fuzz_known_failures.txt" \
        --results "$stage_results" --lines "$stage_lines" --out "$out" \
        >> "$out/nightly.log" 2>&1
      tally_stage $? fuzz "$target"
    done
  fi
  log "fuzzing done in $(( ($(date +%s) - stage_started) / 60 )) min"
fi
# the mutation-testing stage: the Mull build (Clang with Mull's compiler
# plugin and Clang coverage, against the GCC-built dependencies of
# debug_gcc14 as for fuzzing), rebuilt from clean each time since the plugin
# reads extra/qa/mull/mull.yml at compile time, then run_mull.sh over its
# test binaries. Each mutant no test kills, unless listed in
# mull_known_survivors.txt, is a new case of the build 'mull'
if want mull; then
  if [ "$MULL_DAY" != all ] && [ "$MULL_DAY" != "$(date -u +%u)" ]; then
    log "mutation testing skipped: not day $MULL_DAY (MULL_DAY)"
  elif [ ! -x "$MULL_RUNNER" ] || [ ! -f "$MULL_PLUGIN" ]; then
    log "mutation testing skipped: no Mull at $MULL_RUNNER (see extra/qa/mull/README.md)"
  else
    mull_build=$WS/percona-binlog-server-build-mull_clang20
    stage_started=$(date +%s)
    export MULL_CONFIG=$SRC/extra/qa/mull/mull.yml
    if [ ! -f "$mull_build/CMakeCache.txt" ]; then
      log "configuring mull_clang20"
      mull_flags="-fpass-plugin=$MULL_PLUGIN -g -grecord-command-line -fprofile-instr-generate -fcoverage-mapping -O0"
      cmake -S "$SRC" -B "$mull_build" -DCMAKE_BUILD_TYPE=Debug \
        -DCMAKE_C_COMPILER=clang-20 -DCMAKE_CXX_COMPILER=clang++-20 \
        -DWITH_STDLIB_LIBCXX=OFF -DCPP_STANDARD=23 -DBUILD_TESTING=ON \
        -DWITH_PROPERTY_TESTS=ON -DS2N_USE_CRYPTO_SHARED_LIBS=ON \
        "-DCMAKE_PREFIX_PATH=$WS/aws-sdk-cpp-install-debug_gcc14;$WS/boost-install-debug_gcc14" \
        "-DCMAKE_C_FLAGS=$mull_flags" "-DCMAKE_CXX_FLAGS=$mull_flags" \
        -DCMAKE_EXE_LINKER_FLAGS=-fprofile-instr-generate \
        > "$out/configure-mull_clang20.log" 2>&1 ||
        log "CONFIGURE FAILED: mull_clang20 (configure-mull_clang20.log)"
    fi
    log "building mull_clang20"
    # shellcheck disable=SC2046 # one --target per word
    if ! cmake --build "$mull_build" --clean-first --parallel 12 \
        $(printf -- '--target %s ' $("$SRC/extra/qa/mull/run_mull.sh" --targets)) \
        > "$out/build-mull_clang20.log" 2>&1; then
      log "BUILD FAILED: mull_clang20"
      results+=("BUILD FAILED  mull_clang20  (build-mull_clang20.log)")
      record mull_clang20 "" build build-failed "" \
        "see build-mull_clang20.log" 0 >> "$results_file"
      broken=$((broken + 1))
    else
      log "mutation testing"
      python3 "$NIGHTLY/nightly_stages.py" mull \
        --mull-script "$SRC/extra/qa/mull/run_mull.sh" --runner "$MULL_RUNNER" \
        --build "$mull_build" --known-failures "$NIGHTLY/known_failures.txt" \
        --known "$SRC/extra/qa/mull/mull_known_survivors.txt" --timeout 7200 \
        --results "$stage_results" --lines "$stage_lines" --out "$out" \
        >> "$out/nightly.log" 2>&1
      tally_stage $? mull mull
    fi
    unset MULL_CONFIG
    log "mutation testing done in $(( ($(date +%s) - stage_started) / 60 )) min"
  fi
fi
rm -f "$stage_results" "$stage_lines"

duration=$(( ($(date +%s) - started) / 60 ))
{
  echo "new failures: $new, build failures: $broken, known failures: $known_failed, known failures that passed: $unexpected_pass, passed: $passed, skipped (MTR): $skipped"
  echo "duration: $duration min"
  echo
  printf '%s\n' "${results[@]}" | sort
  echo
  echo "Replay a property failure: cd $out/work-<build> && HEGEL_DEFAULT_PROFILE=<profile> <test binary> --run_test=<test case> (profile nightly_<debug|asan|tsan|release|ubsan>; release cases under 'timeout $RELEASE_CASE_TIMEOUT')"
  echo "Replay an MTR failure: cd $WS/dist/<distribution>/mysql-test && BINSRV=$debug_binsrv ./mtr --build-thread=$MTR_BUILD_THREAD binlog_streaming.<test> (log: mtr-<series>-<test>.log)"
  echo "Replay a QA failure: see the command at the top of qa-<series>-<case>.log"
  echo "Replay a fuzzing finding: $WS/percona-binlog-server-build-fuzz_clang20/fuzz/<target> <input> (inputs listed in fuzz-<target>-<finding>.log)"
  echo "A surviving mutant: see mull/<binary>.txt in the run directory and extra/qa/mull/README.md"
} >> "$summary"
python3 -c 'import json,sys; print(json.dumps(dict(zip(["day","started","revision","qa_rotation","new","broken","known","known_passed","passed","skipped","minutes"], sys.argv[1:5]+[int(v) for v in sys.argv[5:]])), indent=1))' \
  "$day" "$started_utc" "$revision" "${rotation[*]:-}" "$new" "$broken" "$known_failed" \
  "$unexpected_pass" "$passed" "$skipped" "$duration" > "$out/run.json"
if [ -n "${OUT_DIR:-}" ]; then
  log "done (OUT_DIR run, history not updated): $new new, $broken build failures, $known_failed known"
  [ $new -eq 0 ] && [ $broken -eq 0 ]
  exit
fi
printf '%s\t%s\t%s\t%s\t%s\t%s\t%s\n' "$day" "$revision" "$new" "$broken" \
  "$known_failed" "$passed" "$duration" >> "$NIGHTLY/history.tsv"
ln -sfn "runs/$day" "$NIGHTLY/latest"
find "$NIGHTLY/runs" -mindepth 1 -maxdepth 1 -type d -mtime +"$KEEP_DAYS" \
  -exec rm -rf {} +
log "done: $new new, $broken build failures, $known_failed known"
[ $new -eq 0 ] && [ $broken -eq 0 ]
