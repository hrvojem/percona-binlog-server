---
number: 112
anchor: rpmprereqs
title: The 0.5.0 RPMs for Oracle Linux 8 and Amazon Linux 2023 install only after undocumented steps (EPEL and a disabled `mysql` module on EL8, an upgrade to the latest release on AL2023), and nothing documents how to install any package
short_title: EL8 and AL2023 RPMs need undocumented setup; no install documentation
type: Bug
component_line: packaging (rpm spec), documentation
status: open
status_text: Open
priority: Medium
component: packaging, README.md
related: PBS-192, PBS-197
reached: Installing the 0.5.0 RPM on Oracle Linux 8 or on an Amazon Linux 2023 host that is not on the newest release, following the README
---
### Summary

Every package depends on `libperconaserverclient24` / `libmysqlclient.so.24` and `percona-server-client`, which come from the Percona repository (`percona-release enable ps-84-lts release`). With that repository enabled, the packages for noble, resolute, trixie, Oracle Linux 9 and CentOS Stream 10 install directly. On CentOS Stream 10 the distribution's own `mysql-libs` 8.4 is enough.

Two RPM targets need more, and nothing says so:

- **Oracle Linux 8:** the RPM is linked against OpenSSL 3 (`libcrypto.so.3(OPENSSL_3.4.0)`), which EL8 has only in EPEL's `openssl3-libs`. It also needs `percona-server-shared`, which dnf hides until the distribution's `mysql` module is disabled. The install succeeds only after `dnf install oracle-epel-release-el8` and `dnf module disable mysql`. The process then loads both OpenSSL 3 (its own) and OpenSSL 1.1 (through `libperconaserverclient`): `ldd` lists `libssl.so.3` and `libssl.so.1.1`. `fetch` worked in the test, but two OpenSSL versions in one process is a risk worth a note or a fix.
- **Amazon Linux 2023:** the RPM needs `libcrypto.so.3(OPENSSL_3.4.0)` and `GLIBCXX_3.4.32` / `CXXABI_1.3.15`. An AL2023 host locked to an older release (the LXD image is 2023.2.20231113 with OpenSSL 3.0.8 and libstdc++ 11) fails with "nothing provides". `dnf --releasever=latest upgrade` (OpenSSL 3.5.5, libstdc++ 14.2.1) makes it install.

The README in 0.5.0, which the RPMs ship as `/usr/share/doc/percona-binlog-server/README.md`, still says "Currently prebuilt binaries are not available" and describes only building from source. It names neither the Percona repository nor the steps above. The Percona repository does not offer the package either (`apt-cache policy` / `dnf list percona-binlog-server` find nothing), so a user starts from a downloaded file.

### Steps to reproduce

1. In a clean `oracle/8` container: install `percona-release`, `percona-release enable ps-84-lts release`, then `dnf install ./percona-binlog-server-0.5.0-1.el8.x86_64.rpm`. It fails: "nothing provides libcrypto.so.3()(64bit)". With EPEL it fails next on `libmysqlclient.so.24`: "mysql-libs … is filtered out by modular filtering". After `dnf module disable mysql` it installs.
2. In a clean `amazonlinux/2023` container from an older image, the same steps fail on `OPENSSL_3.4.0` and `GLIBCXX_3.4.30`–`3.4.32`. After `dnf --releasever=latest upgrade` the package installs.

### Expected behaviour

- Document installation: which repository to enable, and the extra steps per platform (EPEL and the module on EL8, a current AL2023 release), or make the packages pull these in themselves.
- Update the README's "Prebuilt Binaries" section.
- On EL8, consider building `libperconaserverclient` usage and PBS against the same OpenSSL, or document why mixing is safe.

### Tests

Ad hoc, 2026-12-10, as in [[111]]. After the extra steps, every RPM target installs and passes a `fetch` / `list` / `mysqlbinlog` smoke test against Percona Server 8.4.13 in the same container, with both `binlog_server` and `binlog_server-debug`.

@verified Reproduced on 2026-12-10 with the release artifacts of tag `pbs-0.5.0` (`194b340`).
