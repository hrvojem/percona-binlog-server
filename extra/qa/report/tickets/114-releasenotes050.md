---
number: 114
anchor: releasenotes050
title: The 0.5.0 release notes overstate three fixes, leave out binlog encryption and two bug fixes, and list no known issues
short_title: 0.5.0 release notes: overstated fixes, missing entries, no known issues
type: Improvement
component_line: release notes (packaging/debian/changelog, packaging/rpm/binlog-server.spec)
status: open
status_text: Open
priority: Medium
component: release notes
related: PBS-112, PBS-165, PBS-91, PBS-39, PBS-86, PBS-105, PBS-90
reached: The 0.5.0 changelog in the packages (upstream `6924845`, tag `pbs-0.5.0`)
---
### Summary

QA checked each entry of the 0.5.0 release notes against this report, the nightly results and the Jira statuses (2026-12-10). Most entries match what was tested. These do not:

**Entries that claim more than was fixed**

- **PBS-112** "Handle exceptions from malformed event data instead of terminating": the crash is fixed, but a dump from a position inside an event is still not refused. Bytes from inside an event are streamed as an event of their own ([[39]]).
- **PBS-165** "Avoid appending transactions after a closing ROTATE event following an interrupted rotation": only parts 1–2 are in 0.5.0. Where a transaction is stored still depends on how many times `fetch` started ([[89]]). The change also introduced a regression: a start in GTID mode no longer checks the last binlog's encryption record or key (PBS-195, [[109]]).
- **PBS-91** "Allow blocking replicas to connect before storage contains events": true only for a dump that names no binlog. A client that names its binlog (PBS-111, [[38]]) or resumes from a position (PBS-96, [[26]]) is still disconnected while the storage is empty. For a MySQL replica that error is fatal: it stops and needs `START REPLICA`.

**Changes in 0.5.0 that the notes leave out** (Pending Release in Jira)

- **PBS-39** binlog encryption: the largest user-facing feature of the release.
- **PBS-86** `mysqlbinlog --raw` can copy binlogs from the replication source ([[22]]).
- **PBS-105** a purge that cannot delete every file no longer leaves a storage that cannot be opened ([[33]]).
- **PBS-90** the SQL statements a MySQL replica sends in position mode.

(PBS-28, PBS-48, PBS-49, PBS-64 and PBS-65 are internal and need no entry.)

**No known issues**

The notes have no known-issues section. Open in Jira on 2026-12-10 and relevant to anyone deploying 0.5.0:

- High: PBS-76 (events of 16 MB or more cannot be sent to replicas), PBS-104 (AES-CTR keystream reuse after crash recovery), PBS-164 (gapped GTIDs make a rewrite-mode storage grow quadratically), PBS-181 (rewrite mode fails with `verify_checksum` false).
- Medium: PBS-195 (regression from PBS-165), PBS-190 (`binlog_checksum = NONE` on the source stops GTID-mode `pull`), PBS-176 (a short S3 outage stops `pull` for good).
- Packaging: the jammy and bookworm packages cannot be installed ([[111]]), and EL8 and AL2023 need extra steps ([[112]]).

### Expected behaviour

Reword the three entries, add the missing ones, and add a known-issues section, at least for the High issues and the packaging limits.

@verified Checked on 2026-12-10 against `packaging/debian/changelog` at tag `pbs-0.5.0` (`194b340`) and the Jira statuses of that day.
