---
number: 58
anchor: hardeningflags
title: Release builds rely on the distribution compiler's defaults for hardening
type: Improvement
component_line: security · build (CMakeLists.txt)
status: open
status_text: Open
priority: Low
component: build (CMakeLists.txt)
reached: Builds outside Ubuntu's default GCC configuration (other distributions, clang, custom toolchains)
---
### Summary

The release binary built on test-infra is well hardened: PIE, full RELRO (`BIND_NOW`), non-executable stack, stack protector, `_FORTIFY_SOURCE` (the `__*_chk` functions are linked) and CET (IBT, SHSTK). None of it comes from the project, though: `CMakeLists.txt` sets no hardening flags, and all of these are Ubuntu GCC defaults (`-fPIE`, `-fstack-protector-strong`, `-fstack-clash-protection`, `-fcf-protection=full`, `_FORTIFY_SOURCE=3` at `-O2`). A build on a distribution or with a compiler without those defaults ships without them.

### Dependencies

Statically built in: Boost 1.90.0 and AWS SDK for C++ 1.11.774 (`s3-crt`, aws-crt-cpp v0.37.4). System libraries (distribution-patched builds): OpenSSL 3.0.13-0ubuntu3.16, libmysqlclient 8.0.46, libcurl 8.5.0-2ubuntu10.16, zlib 1.3, zstd 1.5.5. The system libraries carry backported fixes, so matching their upstream version numbers against CVE lists would be misleading. A scanner run (osv-scanner or trivy on an SBOM) has not been done.

### Suggested fix

- Set the flags explicitly for release builds (`-fstack-protector-strong -fstack-clash-protection -fcf-protection -D_FORTIFY_SOURCE=3`, `CMAKE_POSITION_INDEPENDENT_CODE ON`, `-Wl,-z,relro,-z,now,-z,noexecstack`), guarded by compiler checks.
- Add a CI step that runs `checksec` on the release binary, and generate an SBOM with a vulnerability scan for the bundled Boost and AWS SDK.

@verified Checked 2026-11-16 on the nightly's release build (`release_gcc14`, `pbt-init` @ `05be2e9`) with `readelf` and `nm`, on Ubuntu 24.04.5.
