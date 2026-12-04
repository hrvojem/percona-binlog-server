---
number: 95
anchor: repeatadapteroverflow
title: `logger_repeat_adapter`: a group id of `SIZE_MAX` overflows `group_id + 1`, wipes every counter and writes out of bounds
type: Bug
component_line: latent memory safety · binsrv (logger_repeat_adapter)
status: open
status_text: Open
priority: Low
component: binsrv (logger_repeat_adapter)
related: PBS-118
reached: A future caller that passes an unchecked or computed group id; no current caller (production uses group 0 only)
---
### Summary

`src/binsrv/logger_repeat_adapter.cpp:46-49` grows the counters with `resize(group_id + 1UZ)`; for `SIZE_MAX` that is `resize(0)`, which clears every group's counter, and the following `counters_[group_id]++` writes outside the buffer. Any id allocates `id + 1` counters with no upper bound; ids of 2^40 and more throw `std::bad_alloc` or `boost::container::length_error` (not a `std::length_error`).

### Reproduction

`logger_repeat_adapter_property_test --run_test=LogRepeatWithMaxGroupIdIsMemorySafe` (disabled by default): the debug build aborts on boost's `Assertion 'this->m_holder.m_size > n'`; a `-DNDEBUG -fsanitize=address` build reports a heap-buffer-overflow at `logger_repeat_adapter.cpp:49`.

### Also pinned by the property test

A repeat message dropped by the logger's level still uses up its group's first slot (counting happens before the level check), and when the wrapped logger throws, the counter has already moved, so the group stays silent until `reset_group()`.

### Suggested fix

Reject group ids at or above a small maximum (a compile-time constant), or check `group_id < max_size()` before the resize.

### Tests

Since `dedc322`: `tests/logger_repeat_adapter_property_test.cpp` (6 cases pass; `LogRepeatWithMaxGroupIdIsMemorySafe` is disabled until this is fixed).

@verified Verified on Linux (Ubuntu 24.04, GCC 14) with MySQL 8.4.8 on the merge of upstream `dd6b598` into `pbt-init` (the QA host, 2026-11-18), harnesses of `pbt-init` @ `dedc322`. Debug build; not run under ASan / TSan / release in the project's build.
