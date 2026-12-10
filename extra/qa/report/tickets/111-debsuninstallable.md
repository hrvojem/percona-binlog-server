---
number: 111
anchor: debsuninstallable
title: The 0.5.0 packages for Ubuntu 22.04 (jammy) and Debian 12 (bookworm) cannot be installed: they depend on a newer libstdc++ and, on bookworm, a newer glibc than the distribution has
short_title: jammy and bookworm packages cannot be installed
type: Bug
component_line: packaging (debian/rules, binlog-server_builder.sh)
status: open
status_text: Open
priority: High
component: packaging
related: PBS-139
reached: Installing `percona-binlog-server_0.5.0-1.jammy_amd64.deb` or `…bookworm_amd64.deb` on a stock system, with or without the Percona repository
---
### Summary

`binlog-server_builder.sh` (`install_toolchain_deb`) builds the jammy package with GCC 14 from the `ppa:ubuntu-toolchain-r/test` PPA, and the bookworm package with GCC 14 from Debian **testing** (it adds `deb http://deb.debian.org/debian testing main` to the build container). dpkg-shlibdeps then records the libraries of those environments:

| Package | Depends (excerpt) | The distribution has |
|---|---|---|
| jammy | `libstdc++6 (>= 14)` | 12.3.0 |
| bookworm | `libc6 (>= 2.38)`, `libstdc++6 (>= 14)` | 2.36, 12.2.0 |

Neither the distribution nor the Percona repository provides these versions, so `apt-get install` fails with "unmet dependencies" and "held broken packages". Forcing the install would not help: the binary needs the newer symbols. The packages for noble, resolute and trixie install and work.

### Steps to reproduce

1. Download the `deb-jammy-x86_64` and `deb-bookworm-x86_64` artifacts of the upstream Packages run for tag `pbs-0.5.0` (run 48437483251).
2. In a clean `ubuntu:22.04` or `debian:12` container, install `percona-release`, run `percona-release enable ps-84-lts release` and `apt-get update`.
3. `apt-get install ./percona-binlog-server_0.5.0-1.jammy_amd64.deb` fails: "Depends: libstdc++6 (>= 14) but 12.3.0-1ubuntu1~22.04.3 is to be installed". On bookworm: "Depends: libc6 (>= 2.38) but 2.36-9+deb12u15 is to be installed", and the same libstdc++6 line.

### Impact

Two of the five Debian-family targets that 0.5.0 builds and publishes cannot be installed at all. CI is green because the Packages workflow only builds and lists the packages; it never installs them.

### Expected behaviour

Build these two targets so that they run on the stock distribution: for example link libstdc++ statically (`-static-libstdc++`) with the newer GCC, or use the distribution's own toolchain, and on bookworm build against bookworm's glibc rather than testing's. Add an install step to the Packages workflow (a clean container of the target, `apt-get install` / `dnf install` of the built package, `binlog_server version`), so that a package that cannot be installed fails CI.

### Tests

Ad hoc, 2026-12-10: the nine x86_64 packages of the `pbs-0.5.0` run, each installed in a clean LXD container on test-infra (`extra/qa/packaging/pkgdriver.sh` and `pkgtest.sh`). Not part of the nightly.

@verified Reproduced on 2026-12-10 with the release artifacts of tag `pbs-0.5.0` (`194b340`).
