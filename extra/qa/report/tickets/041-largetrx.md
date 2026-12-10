---
number: 41
anchor: largetrx
title: A transaction of 4 GiB or more stops `fetch` and `pull` for good
type: Bug
component_line: binsrv/events (reader_context)
jira: PBS-114
jira_overview: PBS-114
status: open
status_text: Open
priority: Medium
component: binsrv/events (reader_context)
reached: `fetch` / `pull` reaching a transaction of 4 GiB or more (a bulk load, a large DELETE or UPDATE in one transaction)
field_order: Status|Priority|Component|Jira|Related
related: PBS-171 (with encryption on, 2 GiB is already enough)
field.Jira: PBS-114
---
### Summary

Every GTID event (ANONYMOUS_GTID_LOG, GTID_LOG, GTID_TAGGED_LOG) carries the length of its transaction as a 64-bit value, and MySQL writes transactions longer than 4 GiB. `reader_context` keeps the expected and current transaction lengths in `std::uint32_t` (`expected_transaction_length_`, `current_transaction_length_` in `reader_context.hpp`) and refuses a larger value (`reader_context.cpp`, about lines 949–994): `transaction length in the anonymous gtid log event is too large` (or the gtid / gtid tagged variant).

### Reproduction

1. On a MySQL 8.4.8 source (position mode), commit one transaction of about 4.7 GB: 100 rows of 1 MiB, then 22 UPDATEs of all of them in the same transaction.
2. Run `binlog_server fetch`: it exits with 1 within a second, logging `std::exception caught: transaction length in the anonymous gtid log event is too large`. The stored `binlog.000001` holds 1,120 bytes; the source's is 4,718,722,653 bytes.
3. Every later `fetch` stops at the same event, and `pull` stops too.

### Impact

- One large transaction (a bulk load, a large DELETE or UPDATE) stops the backup permanently: `fetch` / `pull` can never get past it, and nothing after it is stored.
- Binlogs larger than 4 GiB made of smaller transactions are not affected: the storage and the replication source handle 64-bit offsets (see Tests).

### Expected behaviour

Transactions of any length MySQL can write are accepted and stored.

### Suggested fix

Keep `expected_transaction_length_` and `current_transaction_length_` as `std::uint64_t` and drop the `std::in_range<std::uint32_t>` checks. Note that the storage keeps an incomplete transaction in memory until it ends, so after the fix such a transaction needs that much memory in `fetch` / `pull`; that limit is worth documenting.

### Tests

- `extra/qa/large_binlog_test.py`, case `transaction_over_4gib`: fails as above (a known failure; the nightly runs it on Wednesdays).
- Same harness, case `binlog_over_4gib`: about 1 GB of 1 MiB transactions and one of about 3.5 GB leave a 4,509,253,728-byte binlog. `fetch` stores it byte for byte, a second `fetch` reopens the storage, `list` reports its size, and `mysqlbinlog --raw` through `pull` copies it exactly. Passes.

@verified Verified on Linux (Ubuntu 24.04, GCC 14, debug build) against MySQL 8.4.8, on `pbt-init` @ `3e18239` (upstream main @ `e73a817`).
