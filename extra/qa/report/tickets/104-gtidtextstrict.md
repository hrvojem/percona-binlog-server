---
number: 104
anchor: gtidtextstrict
title: GTID set texts that MySQL accepts are rejected: whitespace inside a set, `+1` or `010`, a UUID with no intervals, an empty interval
type: Bug
component_line: binsrv/gtids
status: open
status_text: Open
priority: Low
component: binsrv/gtids (gtid_set parser)
related: PBS-70, PBS-184 and PBS-188 (the parser's other differences from MySQL)
reached: `search_by_gtid_set` and binlog metadata with a set in one of these spellings
---
### Summary

`extra/qa/gtid_text_oracle_test.py` uses MySQL as the reference. It gives each generated GTID set text to MySQL (`GTID_SUBTRACT(text, '')`) and to `binlog_server`, through `search_by_gtid_set` and through the `added_gtids` of binlog metadata, and compares the sets each one reads. PBS fails with "cannot parse GTID set" on these texts, which MySQL 8.4.8 and 9.7.2 accept (`U` stands for a UUID):

- **Whitespace other than after a comma:** `" U:1"`, `"U :1"`, `"U: 1"`, `"U:1 -3"`, or a set of only whitespace (56 texts). PBS does accept a space or a newline after a comma, so `@@gtid_executed` pasted with its line breaks works.
- **Number spellings:** `U:+1` (MySQL reads `U:1`), and leading zeros such as `U:010` or `U:08` (47 texts).
- **A UUID with no intervals, and stray commas:** `U`, `U:a` (a tag with no interval), `U:1,` and `,U:1` (20 texts).
- **An empty interval:** `U:1-`, which MySQL reads as the empty set (151 texts, most combined with the classes above).
- **Mixed sets** where a later part fails PBS's grammar but MySQL keeps the earlier intervals, such as `U:3:a:7-` (MySQL: `U:3`) (7 texts).

The opposite direction, where PBS accepts what MySQL rejects, is covered by PBS-70 and by the trailing-text, space-before-comma and tag-case cases of the second property suite.

### Impact

An operator who types or pastes a set in one of these spellings into `search_by_gtid_set` gets a parse error instead of an answer. Nothing wrong is stored or returned. A binlog metadata file written by another tool in such a spelling would not load.

### Expected behaviour

Either accept the GTID set grammar that MySQL accepts (skip whitespace between tokens, accept a sign and leading zeros, and accept a UUID with no intervals as contributing nothing), or document the stricter grammar and name the offending position in the error message.

### Tests

`extra/qa/gtid_text_oracle_test.py --mode search` and `--mode metadata`, 10 case classes over about 1,600 generated texts (not in the nightly yet).

@verified Found on 2026-12-04 with a debug build of `pbt-init` at `7532ed4` against MySQL 8.4.8 (both modes) and 9.7.2 (search).
