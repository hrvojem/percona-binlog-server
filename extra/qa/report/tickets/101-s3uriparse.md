---
number: 101
anchor: s3uriparse
title: A storage URI with a raw space fails `fetch` and `pull` with `leftover [boost.url.grammar:4]`
type: Bug
component_line: binsrv (storage_config), operations (logger_helpers)
status: open
status_text: Open
priority: Low
component: storage_config, logger_helpers
related: PBS-159
reached: A `storage.uri` holding a character that must be percent-encoded (a space), `fetch` / `pull`
---
### Summary

Before `fetch` and `pull` open the storage, they log the configuration, including the "masked" storage URI (`src/operations/logger_helpers.cpp:185`). `storage_config::get_masked_uri()` builds a `boost::urls::url` from the configured string (`src/binsrv/storage_config.cpp:25`), and that constructor throws on a URI that is not valid, such as one with a raw space in its path. The process exits 1 with only the parser's error:

```
[info] binlog storage backend type: s3
[error] std::exception caught: leftover [boost.url.grammar:4]
```

The storage backends' own check, which reports "invalid storage backend URI" (`s3_storage_backend.cpp:595-598`), is never reached. `list`, which does not log the URI, gives that message. Neither message says which part of the URI is wrong, or that a space must be written as `%20`. With `%20` the storage works: the path is decoded and the objects are stored under `a b/`.

### Steps to reproduce

Run `fetch` with `"uri": "http://key:secret@127.0.0.1:9000/bucket/a b/storage"`. No S3 server is needed: it fails before the first request.

### Impact

Paths with spaces are common in directory names. The message names an internal Boost grammar and not the setting, so the operator has to guess that `storage.uri` is the problem.

### Suggested fix

Validate `storage.uri` with `parse_absolute_uri` when the configuration is loaded, and fail with "storage.uri is not a valid URI: &lt;reason&gt; (characters such as spaces must be percent-encoded)". Make `get_masked_uri()` not throw: fall back to a fully masked value for a URI that cannot be parsed.

### Tests

`extra/qa/s3_compat_test.py`, case `prefixes` (prefixes `a b` and `a%20b`), on MinIO, Garage and SeaweedFS; not in the nightly.

@verified Reproduced on 2026-11-30 with the nightly's debug build of 2026-11-30, `fetch` and `list`.
