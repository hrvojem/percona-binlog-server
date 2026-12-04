---
number: 11
anchor: timestamp
title: search_by_timestamp accepts out-of-range times and searches a different point in time
type: Bug
component_line: util (ctime_timestamp), search_by_timestamp
jira: PBS-77
jira_overview: PBS-77
status: open
status_text: Open
priority: Medium
component: util (ctime_timestamp), search_by_timestamp
reached: `search_by_timestamp` with a mistyped time
---
### Summary

`util::ctime_timestamp` parses its text with `boost::posix_time::from_iso_extended_string()`. Boost validates the date part, but reads the time part as a duration and adds it to the date, so hours above 23, minutes or seconds above 59 and negative hours are accepted and roll over into other days. `search_by_timestamp` uses this parser for its argument (`search_by_timestamp_operation.cpp`, `ctime_timestamp::try_parse()`), and the documented error for a malformed argument is `Invalid timestamp format`.

### Examples

- `2026-10-06T24:00:00`, `2026-10-06T23:60:00`, `2026-10-06T23:59:60`: all accepted as `2026-10-07T00:00:00`;
- `2026-10-06T25:00:00`: accepted as `2026-10-07T01:00:00`;
- `2026-10-06T99:99:99`: accepted as `2026-10-10T04:40:39`;
- `2026-10-06T1000:00:00`: accepted as `2026-11-16T16:00:00`;
- `2026-10-06T-1:00:00`: accepted as `2026-10-05T23:00:00`;
- `2026-02-29T00:00:00`: rejected (the date part is checked correctly).

### User impact

`search_by_timestamp` selects the binlogs needed for point-in-time recovery. A mistyped time is not reported: the search silently runs for a different point in time, possibly days away, and returns a different list of binlogs. Recovery can then apply transactions past the intended point, or miss binlogs it needs.

### Expected behaviour

Only `YYYY-MM-DDTHH:MM:SS[.fraction]` with hours 00–23 and minutes and seconds 00–59 is accepted. Anything else fails with `Invalid timestamp format`, as other malformed timestamps already do.

### Suggested fix

Validate the text before (or instead of) `from_iso_extended_string()`, for example by parsing the six fields explicitly and checking their ranges, then build the `ptime` from them. A strict format check in the `ctime_timestamp` string constructor makes the MTR test below pass and keeps the existing `search_by_timestamp` test passing.

### Tests

- `tests/config_value_property_test.cpp`: `TimestampParsingMatchesModel` compares parsing of generated timestamps (valid ones, and ones with fields just outside their ranges) with an independent calendar model. It fails in every run today, shrinking to `1400-01-01T00:00:60`. `TimestampRoundTrip` and `TimestampParsingOfArbitraryTextIsSane` pass.
- MTR: `binlog_streaming.search_by_timestamp_invalid_time` runs `search_by_timestamp` on an empty storage with a valid timestamp (expects `Binlog storage is empty`) and with five out-of-range times (each expects `Invalid timestamp format`).

@verified Verified on Linux (Ubuntu 24.04, GCC 14) with the property test and a standalone program printing what each example is parsed as. The MTR test fails on MySQL 8.0.45 and 8.4.8 at the first out-of-range time (`2026-10-06T24:00:00` is reported as `Binlog storage is empty`), and passes on both with a temporary strict format check in `ctime_timestamp`, as does the existing `search_by_timestamp` test. Open on upstream main @ `ee82afa`.
