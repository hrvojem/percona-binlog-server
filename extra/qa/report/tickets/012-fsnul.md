---
number: 12
anchor: fsnul
title: file:// storage URI with %00 in the path opens a different directory
type: Bug
component_line: binsrv/storage (filesystem backend)
jira: PBS-78
jira_overview: PBS-78
status: open
status_text: Open
priority: Low
component: binsrv (filesystem_storage_backend)
reached: A `storage.uri` containing an encoded NUL character
---
### Summary

`filesystem_storage_backend` takes its root directory from the percent-decoded path of `storage.uri` (`root_path_ = uri.path()`, `filesystem_storage_backend.cpp:91`). A `%00` in the URI becomes a NUL character inside the path. The checks that follow (`std::filesystem::exists()`, `is_directory()`) and every later file operation pass the path to the operating system as a C string, which ends at the NUL, so they work on the directory before it.

### Reproduction

With `/tmp/pbs-nul-probe/data` existing and `storage.uri` set to `file:///tmp/pbs-nul-probe/data%00/elsewhere`:

- the backend is created; its description is `local filesystem - /tmp/pbs-nul-probe/data\0/elsewhere`;
- `list_objects()` lists the contents of `/tmp/pbs-nul-probe/data`;
- `put_object()` fails with `cannot open underlying tmp object file for writing`.

### Impact

Only reachable with a malformed configuration file. The storage then reads a directory other than the one configured, and writes fail with an error that does not point at the URI.

### Expected behaviour

A storage URI whose decoded path contains a NUL character is rejected when the backend is created, with an `invalid storage backend URI`-style error.

### Suggested fix

After decoding, reject a path containing `'\0'` in `filesystem_storage_backend` (and check the same for the S3 backend's path and bucket).

### Tests

`tests/config_value_property_test.cpp`: `FilesystemStorageUriMatchesModel` builds `file://` URIs for generated directory names, with or without host, port, user info, query, fragment and an embedded NUL, and checks that the backend accepts exactly the plain ones and that object URIs point inside the directory. Only the NUL case fails, in every run.

@verified Verified on Linux (Ubuntu 24.04, GCC 14) with the property test and a standalone program creating the backend and calling `list_objects()` and `put_object()`. Open on upstream main @ `ee82afa`.
