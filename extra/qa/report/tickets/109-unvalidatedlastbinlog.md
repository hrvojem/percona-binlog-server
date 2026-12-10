---
number: 109
anchor: unvalidatedlastbinlog
title: Since PBS-165, a start in GTID mode no longer checks the last binlog's encryption record or key, so a damaged record or a wrong keyring is accepted and only readers notice
short_title: GTID-mode start no longer checks the last binlog's encryption record
type: Bug
component_line: binsrv/storage (rewrite mode start-up) · regression from PBS-165
jira: PBS-195
jira_overview: PBS-195
status: open
status_text: Open
priority: Medium
component: binsrv/storage, operations (collector_context, rewrite mode)
related: PBS-165, PBS-126, PBS-161, PBS-136, PBS-137
reached: GTID mode (always rewrite mode), encrypted storage: the last binlog's metadata edited or damaged, or the keyring replaced by one with the same KEK id and other bytes, then `fetch` or `pull` started
field_order: Status|Priority|Component|Jira|Introduced in|Related
field.Jira: PBS-195
field.Introduced in: PBS-165 (`cb2e46c`, `aaa11e9`; merged into `pbt-init` as `7bf911f`)
---
### Summary

Before PBS-165, a start of `fetch` or `pull` reopened the last binlog to append to it. To do that it had to read and validate that binlog's `encryption` record: cipher name, IV and key lengths, GCM tag. It also had to unwrap the file key with the KEK the record names, and with an AES-256-GCM KEK the unwrap checks the tag. A damaged record or a wrong KEK was therefore refused at start with a clear error, and nothing was written.

Since PBS-165, a start in rewrite mode opens a new binlog whenever the last one holds events. The last binlog's record is never read at start, and its key is never unwrapped. Every check that came with appending is now skipped:

- **Metadata edits.** In the encryption record of the last binlog: an unknown, weaker or non-CTR cipher, a shortened data IV, file key or key-wrapping IV, a removed key IV, a tag added to a CTR-wrapped key, a changed or shortened GCM tag, a changed GCM-wrapped key or key IV, or a `kek_id` naming another GCM KEK. `fetch` now exits 0 and stores new binlogs. `metadata_tamper_test.py` found 16 such cases. On 2026-11-28, before the merge, each of them was a clean refusal.
- **Readers fail later.** When `pull` reaches the edited binlog, it drops the connection without an error packet ("Lost connection to MySQL server during query"). Every binlog after it is unreachable through `pull`, although `fetch` reports success every time.
- **Wrong keyring with a GCM KEK.** The keyring holds the right KEK id with other key bytes, for example a wrong backup or an attacker's key. Every `fetch` now exits 0 and writes the new binlogs under that key. `keyring_test` cases `a_kek_replaced_gcm` and `e_wrong_keyring_gcm`: 8,497 and 25,491 bytes were stored that the operator's keyring cannot read. Before the merge, both were refused at the first start. In position mode they are still refused, unless a rotation comes first (ticket 85, PBS-161, case `a_kek_replaced_gcm_rotated`).

The same change also fixes several older tickets in GTID mode, because PBS no longer appends to the edited binlog. Those are [[62]] (encryption record removed), [[63]] (record transplanted), [[86]] (encryption turned on for a plain storage) and the reordered-index case of [[53]].

### Steps to reproduce

1. Run `fetch` in GTID mode with an encrypted storage against MySQL 8.4.8 until it has written three binlogs.
2. In `binlog.000003.json`, change `encryption/file_data_envelope/cipher` from `AES-256-CTR` to `AES-256-CBC`.
3. Commit more transactions and run `fetch`. It exits 0, logs "successfully fetched everything and disconnected" and writes `binlog.000004`. Before PBS-165 it refused to start.
4. Start `pull` and run `mysqlbinlog --read-from-remote-server --to-last-log binlog.000001`. It exits 1 with "Lost connection to MySQL server during query" at `binlog.000003`. `binlog.000004` is never served.

### Impact

A damaged or edited storage, or a wrong keyring, is no longer reported by the process that runs all the time and has monitoring on it. It is found when someone tries to read the backup. With a wrong keyring, every binlog written in the meantime can only be read with a key the operator does not have.

### Expected behaviour

At start, before opening the new binlog, validate the last binlog's encryption record the way the append path did, and unwrap its file key with the configured keyring. Refuse to start when either step fails. It would be even better to bind the KEK to its key bytes (PBS-161).

### Tests

- `extra/qa/metadata_tamper_test.py --mode gtid`: the 16 cases listed in `qa_known_failures.txt` under this ticket, about 10 min.
- `extra/qa/keyring_test.py --mode gtid`: cases `a_kek_replaced_gcm` and `e_wrong_keyring_gcm`.

Both harnesses are in the nightly rotation (Saturday and Thursday), now as known failures of this ticket.

@verified Found on 2026-12-08 in a full QA rotation run on `7ca9067` (the nightly's debug build, merged code). The same cases passed on 2026-11-28 and 2026-12-03, before the merge.
