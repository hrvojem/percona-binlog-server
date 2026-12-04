---
number: 79
anchor: timestampoverflow
title: `util::microseconds_to_high_resolution_time_point` overflows a signed 64-bit value for timestamps beyond the year 2262
type: Bug
component_line: undefined behaviour · util (timestamp_helpers), binsrv/events
jira: PBS-145
jira_overview: PBS-145
status: open
status_text: Open
priority: Low
component: util (timestamp_helpers), binsrv/events (gtid_log_body, gtid_tagged_log_body_impl)
reached: Not reachable in `binlog_server` today: only tests call the getters that use it
---
### Summary

`util::microseconds_to_high_resolution_time_point()` (`src/util/timestamp_helpers.cpp:40`) builds a `high_resolution_clock::time_point`, which counts nanoseconds in a signed 64-bit value, from a count of microseconds. The conversion multiplies by 1,000 with no range check, so any value above 9,223,372,036,854,775 µs (a date in the year 2262) overflows, which is undefined behaviour for a signed type. The function is declared `noexcept` and returns whatever the overflow leaves.

Its callers are `get_immediate_commit_timestamp()` and `get_original_commit_timestamp()` of the GTID_LOG and GTID_TAGGED_LOG bodies (`gtid_log_body.hpp:52` and `69`, `gtid_tagged_log_body_impl.hpp:113` and `130`). The commit timestamps in those events come from the source (7 or 8 bytes each), so a source can send a value in the overflowing range.

### Reproduction

Run the unit test `event_test` of a build with `-fsanitize=undefined`. Its case `EventGtidTaggedBodySizesAroundVarlenBoundaries` passes 2<sup>60</sup> µs:

```
/usr/include/c++/14/bits/chrono.h:227:38: runtime error: signed integer overflow: 1152921504606846976 * 1000 cannot be represented in type 'long int'
    #3 util::microseconds_to_high_resolution_time_point(unsigned long) src/util/timestamp_helpers.cpp:40
    #4 EventGtidTaggedBodySizesAroundVarlenBoundaries::test_method() tests/event_test.cpp:665
```

### Impact

- None in `binlog_server` today: nothing in `src/` calls the two getters. Printing an event formats the raw microsecond value, and the encoders read the raw value as well. Only the tests call them.
- It becomes reachable from the source's data as soon as product code uses those getters (comparing commit timestamps, lag reporting): the result for an absurd timestamp is then undefined.

### Expected behaviour

The conversion is defined for every 64-bit count of microseconds: it rejects a value that does not fit, or returns a type that holds it.

### Suggested fix

- Return a time point that counts microseconds (`std::chrono::time_point<clock, std::chrono::microseconds>`), which holds every value the events can carry; or
- check the range and throw `std::out_of_range` (dropping `noexcept`), so that an event with such a timestamp is rejected like other invalid data.

### Also found by the same run

This is the only report of the first UndefinedBehaviorSanitizer run over the project's own code: all 27 unit and property test binaries, and 25 runs of 20 QA harnesses against a `binlog_server` built the same way (the attack tests, replicas, TLS, S3 storage and the listener fuzzers), which gave no report. Boost and the AWS SDK were not instrumented, and MTR was not run with this build. With the instrumentation, GCC 14 reports `-Wconversion` at `byte_span_inserters.hpp:211`, `flag_set.hpp:172` and `gtid_set.cpp:144`, which it does not otherwise; the build needs `-Wno-error=conversion`.

**Update (2026-11-18):** the same limit shows with a wrong clock, not only in tests. With binlog_server started at a clock in 2300 (libfaketime), `std::chrono::system_clock::now()` overflows: the listener's `SELECT UNIX_TIMESTAMP()` answered -8032952068 (`network_service.cpp:935`) and telemetry wrote `-8032952053-<tag>.json` (`telemetry.cpp:172`), which its cleanup skips for ever. Separately, after 2106-02-07 the timestamps of generated events wrap through the `std::uint32_t` cast (`common_header.cpp:41`; a binlog format limit shared with MySQL, but without a warning): in GTID mode `max_timestamp` came out as 2027-10-18. A clock at 2100 and just before the 2106 wrap worked. Only reachable with a badly wrong clock.

### Tests

The nightly's `ubsan` stage (added in `fdeb659`): build `ubsan_gcc14`, the unit tests and every property test case (500 cases each, about 11 minutes). This report is its known failure `ubsan_gcc14:unit_tests` in `extra/qa/nightly/known_failures.txt`; any other report is a new failure. Since `dedc322`: `extra/qa/clock_test.py`, case `future/y2300` in both modes, a known failure of this ticket.

@verified Verified on Linux (Ubuntu 24.04, GCC 14.2 with `-fsanitize=undefined,float-divide-by-zero,float-cast-overflow` on the `debug_gcc14` preset; source at `a460d17`, the product code of `pbt-init` @ `fdeb659`), 2026-11-16. That no product code calls the getters is from a search of `src/`.
