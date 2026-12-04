---
number: 65
anchor: s3bufferdir
title: The S3 backend buffers binlog data in a local directory whose modes come from the umask, and trusts an existing buffer directory
type: Bug
component_line: security · binsrv (s3_storage_backend)
jira: PBS-138
jira_overview: PBS-138
status: open
status_text: Open
priority: Medium
component: binsrv (s3_storage_backend)
related: PBS-129, PBS-130
reached: S3 storage on a host with other local accounts, every writing mode
---
### Summary

The S3 backend keeps the binlog being written in a local file and uploads it from there. Without `fs_buffer_directory`, that file is `$TMPDIR/<uuid>/<uuid>`, created with `std::filesystem::create_directories()` and an `fstream` (`s3_storage_backend.cpp:560-591`, `822-849`), with no explicit mode. Under the usual umask 022 the directory is 0755 and the file 0644. Opening a binlog for append downloads the whole object into it, and so does the start-up resize. The file holds exactly what goes to S3: plaintext binlog data when storage encryption is off.

A configured `fs_buffer_directory` that already exists is accepted without a check of its owner or mode (the shipped `main_config.json` uses `/tmp/binsrv`). The file is opened again by path after the download, and again for the resize.

PBS-129 and PBS-130 describe the same two weaknesses, but for the filesystem storage directory only, and `file_security_test.py` runs only there.

### Reproduction

1. Start `pull` on an S3 storage (the local S3 gateway) under umask 022, without `fs_buffer_directory` and with `TMPDIR` pointing at a fresh directory, and let it catch up with the source.
2. The buffer is `$TMPDIR/<uuid>/<uuid>`: the directory is 0755 and the file 0644. The file (3,308 bytes) holds the binlog in clear, the rows' payload included.
3. With `fs_buffer_directory` pointing at an existing directory of mode 0777, `pull` starts without a warning and puts its 0644 buffer file there.

The swap of the buffer file was run later from the same account, standing in for a second one: see the third-pass update below.

### Impact

- Default buffer directory: any local user can list `/tmp`, enter the 0755 directory and read the active binlog (row data, statements) of a deployment whose bucket they cannot access.
- Pre-created buffer directory: a local user who creates `/tmp/binsrv` before PBS first starts owns it. They can swap the buffer file between the download and the reopen: a regular file with content of their choosing is uploaded as the binlog object, and a symlink is followed, so a file PBS can write (the keyring, for example) is truncated or appended to, and its content uploaded to the bucket.

### Expected behaviour

The buffer directory is private to the PBS account (0700, files 0600), and an existing directory that another account owns or can write to is refused.

### Suggested fix

- Create the default directory 0700 (as `mkdtemp` does) and the files 0600 with `O_EXCL | O_NOFOLLOW`.
- Refuse an existing `fs_buffer_directory` that is not owned by the process's user or is writable by group or others.
- Keep one file descriptor open across download, resize and upload instead of opening the path again.

**Update (2026-11-16, third pass):** the swap was run. The backend downloads the binlog object into the buffer file and then opens that file again by path (`s3_storage_backend.cpp:830-840` in `do_open_stream`, `780-791` in `do_resize_object`, no `O_NOFOLLOW`). A watcher renames its own entry over the buffer file as soon as it appears in a 0777 `fs_buffer_directory`; the window lasts for the whole download and the swap won 5 of 5 tries in each variant. A regular file: the bucket object becomes 51,487 bytes the watcher wrote plus 675 bytes of new events, `fetch` exits 0. A symlink to a 0600 canary file outside the directory: the canary gets the events appended (or is truncated from 51,487 to 824 bytes when the swap hits the start-up resize) and its content is uploaded as the binlog object. In a build with assertions a symlink to a file of another size ends `fetch` with SIGABRT (`s3_storage_backend.cpp:366`); the release build has no such check and the swap won 5 of 5 there too. The watcher ran as the same account, using only operations another account has in a 0777 directory without the sticky bit (list, create its own entry, rename it over the buffer file); a second account and a sticky directory were not tested.

### Tests

`extra/qa/file_security_test.py`, case `s3_buffer` (added in `7746110`; Fridays in the nightly, against the local S3 gateway, only with `--s3-bucket-dir`), listed in `extra/qa/nightly/qa_known_failures.txt`. It checks the modes of the default buffer and that a 0777 `fs_buffer_directory` is refused. The swap of the buffer file by another account has no test. Since `eb0194d`: `extra/qa/file_security_test.py`, case `s3_buffer_swap` (Fridays in the nightly), a known failure of this ticket.

@verified Verified on Linux (Ubuntu 24.04, GCC 14, the nightly's debug build of 2026-11-15; `pbt-init` @ `384d200` changes no product code after it, upstream main @ `2b18690`) with MySQL 8.4.8, 2026-11-16, against Versity S3 Gateway: the modes, the plaintext content and the accepted 0777 directory. The file swap verified on `eb0194d` with the debug and release builds, from the same account (the third-pass update); a second account was not available.
