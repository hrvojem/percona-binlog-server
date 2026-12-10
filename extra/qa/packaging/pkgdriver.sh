#!/bin/bash
# Installs the release packages in clean LXD containers, one per target, in
# parallel, and runs pkgtest.sh in each (tickets 111-113). Needs sudo and an
# initialized LXD; put the packages and pkgtest.sh in ~/ws/pkg-0.5.0 first.
# Results: ~/ws/pkg-0.5.0/results/<target>.txt
P=~/ws/pkg-0.5.0; OUT=~/ws/pkg-0.5.0/results; mkdir -p $OUT
targets="jammy:ubuntu:22.04:deb noble:ubuntu:24.04:deb resolute:ubuntu:26.04:deb bookworm:images:debian/12:deb trixie:images:debian/13:deb el8:images:oracle/8:rpm el9:images:oracle/9:rpm el10:images:centos/10-Stream/cloud:rpm amzn2023:images:amazonlinux/2023:rpm"
one() {
  t=$1; img=$2; fam=$3; c=pkg-$t
  pkg=$(ls $P/*.$t.*.rpm $P/*_*.${t}_amd64.deb 2>/dev/null | head -1)
  sudo -n lxc launch -q "$img" $c >/dev/null 2>&1 || { echo "verdict=launch failed" > $OUT/$t.txt; return; }
  for i in $(seq 1 60); do sudo -n lxc exec $c -- sh -c 'getent hosts repo.percona.com' >/dev/null 2>&1 && break; sleep 2; done
  # the LXD Oracle Linux 9 image has no AppStream repository (perl for Percona Server)
  [ $t = el9 ] && sudo -n lxc exec $c -- sh -c 'printf "[ol9_appstream]\nname=OL9 AppStream\nbaseurl=https://yum.oracle.com/repo/OracleLinux/OL9/appstream/x86_64/\ngpgcheck=0\nenabled=1\n" >/etc/yum.repos.d/appstream.repo'
  sudo -n lxc file push -q ~/ws/pkg-0.5.0/pkgtest.sh $c/root/pkgtest.sh
  sudo -n lxc file push -q "$pkg" $c/root/
  sudo -n lxc exec $c -- bash /root/pkgtest.sh $fam /root/$(basename "$pkg")
  sudo -n lxc file pull -q $c/root/result.txt $OUT/$t.txt
  sudo -n lxc file pull -q $c/root/pkgtest.log $OUT/$t.log
}
for x in $targets; do
  t=${x%%:*}; rest=${x#*:}; fam=${rest##*:}; img=${rest%:*}
  one $t $img $fam &
done
wait
echo ALL_DONE
