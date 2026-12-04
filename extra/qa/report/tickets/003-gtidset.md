---
number: 3
anchor: gtidset
title: gtid_set does not validate GNO bounds (parser overflow, interval bounds, binary decoder)
short_title: gtid_set does not validate GNO bounds
type: Bug
component_line: binsrv/gtids
jira: PBS-70
jira_overview: PBS-70
status: open
status_text: Open
priority: Medium
component: binsrv/gtids
reached: `search_by_gtid_set`, PREVIOUS_GTIDS_LOG events
---
### Summary

`binsrv::gtids::gtid_set` accepts GNOs outside the valid range `[1, 9223372036854775807]` (INT64_MAX, as in MySQL Server) in several places, and can end up holding values it cannot print and parse back.

### Issues

1. **GNO overflow in the text parser.** `parse_gno()` has no overflow check (see its `// TODO: add overflow checks`), so values wrap: `uuid:100000000000000000000` becomes GNO `7766279631452241920`, and `uuid:18446744073709551617` (2^64 + 1) becomes GNO `1`.
2. **`add_interval()` doesn't check the upper bound.** Only the lower bound is validated. `add_interval(u, tag, 1, 9223372036854775808)` is accepted. With `UINT64_MAX`, `upper + 1` wraps to 0 and leaves an empty entry, so `is_empty()` returns `false` for a set with no GTIDs.
3. **`subtract_interval()` with an upper bound of `UINT64_MAX` removes nothing**, because of the same wraparound. It's public API, though nothing in production calls it.
4. **The binary decoder accepts sets it can't represent as text.** `process_intervals()` only checks `upper <= lower`. A TSID with zero ranges (the entry is created before ranges are read), a nil UUID, or a range starting at GNO 0 is accepted, and the resulting `str()` fails to parse back (`cannot parse GTID set`).

### User impact

- `search_by_gtid_set` gives wrong answers instead of a parse error. Searching for `<server_uuid>:18446744073709551617` succeeds and returns the binlog containing GNO 1.
- GTID sets are persisted in storage metadata as text (`boost::lexical_cast` through `operator<<` and `operator>>`). A set that cannot be parsed back from its own text could make the storage unreadable on the next start.

### Expected behaviour

- Text parsing rejects any GNO outside `[1, max_gno]`, including values that overflow 64 bits, with `std::invalid_argument`.
- `add_interval()` validates both bounds.
- `subtract_interval()` handles `UINT64_MAX` without wrapping around, either by rejecting it or by clamping it to `max_gno`.
- The binary decoder rejects zero-range TSIDs, nil UUIDs and ranges outside `[1, max_gno + 1)`.

### Tests

- Property tests (`tests/gtid_set_property_test.cpp`, `-DWITH_PROPERTY_TESTS=ON`): `GtidSetParseRejectsOutOfRangeGno`, `GtidSetAddIntervalRejectsOutOfRangeUpperBound`, `GtidSetSubtractIntervalBeyondMaxGnoRemovesTail`, `GtidSetDecodedFromBinaryIsPrintable`.
- MTR: `binlog_streaming.search_by_gtid_set_gno_range` covers issues 1 and 2 through the command line.

**Update (2026-12-04):** MySQL's upper bound is one lower than stated above. `GTID_SUBTRACT('U:9223372036854775807', '')` fails with "Malformed GTID set specification" on MySQL 8.4.8 and 9.7.2, so MySQL's largest valid GNO is 9223372036854775806 (2^63 - 2). PBS accepts 9223372036854775807 in `search_by_gtid_set` and in binlog metadata: `max_gno` in `src/binsrv/gtids/common_types.hpp:40` is INT64_MAX. The expected range is therefore [1, 9223372036854775806]. Found by `extra/qa/gtid_text_oracle_test.py`, case `gno_int64_max` (10 texts); see also [[104]] for texts in the other direction.

@verified Verified by property tests and standalone programs (Homebrew LLVM 21, Boost 1.90) and by reading the code. Confirmed on Linux (Ubuntu 24.04, GCC 14, debug and ASAN builds) with the same four failing properties. The MTR test `search_by_gtid_set_gno_range` fails on MySQL 8.0.45 and 8.4.8 at case 4: `<server_uuid>:18446744073709551617` is accepted and the command exits 0. Still open on upstream main @ `ee82afa`.
