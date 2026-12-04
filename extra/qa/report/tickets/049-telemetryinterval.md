---
number: 49
anchor: telemetryinterval
title: Telemetry intervals are not validated: 0 or more than ~292 years makes `pull` write reports in a tight loop
type: Bug
component_line: binsrv (telemetry, telemetry_config)
jira: PBS-122
jira_overview: PBS-122
status: fixed
status_text: Fixed upstream
article_status: Fixed upstream in `2e9648c` (PBS-122)
priority: Low
component: binsrv (telemetry, telemetry_config)
reached: A `telemetry` section with `scrape_interval` 0, or `grace_interval` / `scrape_interval` beyond ~292 years
field_order: Status|Priority|Component|Introduced in
field.Introduced in: `985ef28` (PBS-41)
---
### Summary

`telemetry_config` accepts any `grace_interval`, `scrape_interval` and `history_keep_interval`. `telemetry::impl` re-arms its timer with `timer_.expires_after(scrape_interval_)` after every report. With `scrape_interval: 0` the timer expires at once, so `pull` writes a report (temp file, two fsyncs, rename) and an info log line as fast as it can. An interval above ~292 years (for example `"200000d"`) overflows when the `std::chrono::seconds` value is converted to the timer's nanoseconds, and the timer also expires at once. With such a `scrape_interval` `pull` loops the same way. With such a `grace_interval` the first report is written immediately instead of never.

### Reproduction

1. Start `pull` with `"telemetry": {"path": "<dir>", "grace_interval": "0", "scrape_interval": "0"}`.
2. After 8 seconds the log holds 830–1300 `telemetry: wrote report` lines (100–170 a second), and the log grows by 20–30 KB a second.
3. Repeat with `"grace_interval": "1s", "scrape_interval": "200000d"`: over 1000 reports in 8 seconds, not one.
4. Repeat with `"grace_interval": "200000d"`: a report is written at once, where none is expected for ~550 years.

`pull` keeps serving replicas throughout; its CPU use was 10–13%, mostly in fsync.

### Impact

A mistyped or "effectively never" interval turns telemetry into a continuous fsync loop: the log grows by gigabytes a day and the disk sees constant small synchronous writes. The report directory itself stays small, because each new report in the same second replaces the previous one.

### Expected behaviour

The configuration is refused with a message naming the setting when an interval is 0 (for `scrape_interval`) or larger than the timer can represent. Alternatively, the values are clamped to a sensible range, such as at least 1 minute and at most a year.

### Suggested fix

Validate the three intervals when `telemetry_config` is read: `scrape_interval` &gt; 0, and every interval at most `std::chrono::duration_cast<std::chrono::seconds>(steady_timer::duration::max())` (or a much smaller documented limit). `time_unit::get_value()` can also overflow (`base_value_ * multiplier`), so check that multiplication in its constructor as well.

### Resolution

Fixed upstream in `2e9648c` ("PBS-122 Telemetry intervals are not validated"), with the clamping alternative above: each interval is clamped into a range when read (scrape 10 s to 7 days, grace 20 s to 2 days, history 60 s to 7 days, the limits of Percona Server's telemetry component), in the unsigned domain so that an overflowing value lands on the maximum, and `pull` logs the intervals it uses once. The clamp is silent. Upstream added the MTR tests `telemetry_interval_clamp` and `telemetry_interval_clamp_min`.

Verified on `pbt-init` @ `39901d2` (debug build, MySQL 8.4.8): in `extra/qa/telemetry_test.py`, re-timed for the new minimums, `scrape_zero` writes 3 reports in 45 s with the logged intervals 20 s / 10 s, `scrape_negative` and `scrape_huge` are clamped to 7 days (one report) and `grace_huge` to 2 days (none); the three cases were removed from the nightly's known failures. The six telemetry MTR tests pass on 8.0.45, 8.4.8 and 9.7.2.

### Tests

`extra/qa/telemetry_test.py`, cases `scrape_zero`, `scrape_huge` and `grace_huge` (every night): known failures of this ticket. `scrape_negative` (`106751991167301d`, which becomes negative after the cast) happens not to loop and passes.

@verified Verified on Linux (Ubuntu 24.04, GCC 14, debug build) against MySQL 8.4.8, on `pbt-init` @ `1238eaa` (upstream main @ `2d7dc80`).
