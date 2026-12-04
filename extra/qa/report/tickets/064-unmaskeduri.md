---
number: 64
anchor: unmaskeduri
title: The "masked" storage URI is logged with the S3 secret when the secret is not percent-encoded
type: Bug
component_line: security · binsrv (storage_config)
jira: PBS-159
jira_overview: PBS-159
status: open
status_text: Open
priority: Low
component: binsrv (storage_config), operations (logger_helpers)
reached: An S3 `storage.uri` whose secret access key holds a `/` that was not encoded as `%2F`, every mode
---
### Summary

`storage_config::get_masked_uri()` (`storage_config.cpp:24-30`) parses the URI with Boost.URL and replaces the user info with `***:***` only when the parser reports one. AWS secret keys use the base64 alphabet, which includes `/`. The README says to encode it as `%2F`, but nothing enforces that. When a raw `/` comes right after the colon, or after digits only, the URI parses as host, port and path with no user info, and the line `binlog storage backend URI (masked): …` carries the whole secret. The line is written at info level before the storage is created, so it is there even though the run then fails.

### Reproduction

`binlog_server fetch` with these storage URIs (made-up credentials; every run exits 1, and every log holds the secret in the "(masked)" line):

- `s3://AKIAAUDITKEY:/SeCrEtAuDiTvAlUe1234@bucket.us-east-1/vault` (the secret starts with `/`);
- `s3://AKIAAUDITKEY:123/SeCrEtAuDiTvAlUe1234@bucket.us-east-1/vault` (only digits before the first `/`);
- `http://AKIAAUDITKEY:/SeCrEtAuDiTvAlUe1234@127.0.0.1:9/bucket/vault` (the endpoint form).

### Impact

- An operator who pastes a raw secret key of that shape gets a failing start and, without noticing, the secret in the log file (0644 under umask 022, PBS-129) or on stdout, where log readers and log shippers pick it up.
- Other unencoded shapes make the URL parser throw; that message holds no input, so they do not leak.
- `extra/qa/secrets_exposure_test.py` always percent-encodes its credentials, so the "none found" result of 2026-11-16 does not cover this path.

### Expected behaviour

A storage URI that cannot be masked reliably is never printed.

### Suggested fix

- In `get_masked_uri()`, when the raw string has an `@` after the scheme but the parsed URL has no user info (or parsing fails), print a fixed placeholder such as `s3://***`.
- Better, reject such URIs in `storage_config::validate()`, before anything is logged, with a message that names percent-encoding.

### Tests

`extra/qa/secrets_exposure_test.py`, cases `s3_unencoded_slash_first`, `s3_unencoded_digits_then_slash` and `s3_unencoded_endpoint` (added in `7746110`; Wednesdays in the nightly), listed in `extra/qa/nightly/qa_known_failures.txt`. Its seven earlier runs still find nothing.

@verified Verified on Linux (Ubuntu 24.04, GCC 14, the nightly's debug build of 2026-11-15; `pbt-init` @ `384d200` changes no product code after it, upstream main @ `2b18690`) with MySQL 8.4.8 in position mode, 2026-11-16.
