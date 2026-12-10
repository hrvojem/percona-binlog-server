#!/bin/bash
# Runs inside a clean container: pkgtest.sh <deb|rpm> <package file>
# Writes key=value lines to /root/result.txt and a full log to /root/pkgtest.log
set -u
FAMILY=$1 PKG=$2
R=/root/result.txt; : >"$R"
exec >/root/pkgtest.log 2>&1
rec() { printf '%s=%s\n' "$1" "$(printf '%s' "$2" | tr '\n' ' ' | cut -c1-600)" >>"$R"; }
export DEBIAN_FRONTEND=noninteractive

if [ "$FAMILY" = deb ]; then
  for i in 1 2 3; do apt-get update -q && break; sleep 5; done
  apt-get install -y -q wget curl gnupg2 lsb-release ca-certificates >/dev/null
  out=$(apt-get install -y -q "$PKG" 2>&1); rc=$?
  rec install_without_percona_repo "rc=$rc $(echo "$out" | grep -E 'Depends|E:|unmet' | head -6)"
  [ $rc = 0 ] && apt-get purge -y -q percona-binlog-server >/dev/null
  codename=$(lsb_release -sc)
  if wget -q "https://repo.percona.com/apt/percona-release_latest.${codename}_all.deb" -O /tmp/pr.deb; then
    apt-get install -y -q /tmp/pr.deb >/dev/null; rec percona_release "ok ($codename)"
  else
    wget -q "https://repo.percona.com/apt/percona-release_latest.generic_all.deb" -O /tmp/pr.deb && apt-get install -y -q /tmp/pr.deb >/dev/null
    rec percona_release "no package for $codename, used generic"
  fi
  percona-release enable ps-84-lts release >/dev/null 2>&1
  apt-get update -q >/dev/null 2>&1
  rec repo_offers_pbs "$(apt-cache policy percona-binlog-server 2>&1 | grep -E 'Candidate|Unable' | head -2)"
  out=$(apt-get install -y -q "$PKG" 2>&1); rc=$?
  rec install_with_percona_repo "rc=$rc $(echo "$out" | grep -E 'Depends|E:|unmet|but' | head -8)"
else
  . /etc/os-release
  rec os "$ID $VERSION_ID"
  dnf -y -q install wget curl >/dev/null 2>&1
  out=$(dnf -y install "$PKG" 2>&1); rc=$?
  rec install_without_percona_repo "rc=$rc $(echo "$out" | grep -E 'nothing provides|Problem|Error' | head -6)"
  [ $rc = 0 ] && dnf -y -q remove percona-binlog-server >/dev/null
  out=$(dnf -y install https://repo.percona.com/yum/percona-release-latest.noarch.rpm 2>&1); rc=$?
  rec percona_release "rc=$rc"
  percona-release enable ps-84-lts release >/dev/null 2>&1
  EXTRA=""
  case "$ID-$VERSION_ID" in
    ol-8*) dnf -y install oracle-epel-release-el8 >/dev/null 2>&1; dnf -y module disable mysql >/dev/null 2>&1; EXTRA="oracle-epel-release-el8, module disable mysql";;
    amzn-*) dnf -y --releasever=latest upgrade >/dev/null 2>&1; EXTRA="dnf --releasever=latest upgrade";;
  esac
  dnf -y install perl >/dev/null 2>&1
  rec extra_steps "$EXTRA"
  rec repo_offers_pbs "$(dnf -q list --available percona-binlog-server 2>&1 | tail -2)"
  out=$(dnf -y install "$PKG" 2>&1); rc=$?
  rec install_with_percona_repo "rc=$rc $(echo "$out" | grep -E 'nothing provides|Problem|Error|conflicts' | head -8)"
fi
if ! command -v binlog_server >/dev/null; then rec verdict "not installed"; exit 0; fi

rec version "$(binlog_server version 2>&1 | head -2)"
rec version_debug "$(binlog_server-debug version 2>&1 | head -2)"
rec ldd_missing "$(ldd /usr/bin/binlog_server | grep -c 'not found')"
rec config_mode "$(stat -c '%a %U:%G' /etc/percona-binlog-server/main_config.json)"
rec installed_files "$( (dpkg -L percona-binlog-server 2>/dev/null || rpm -ql percona-binlog-server) | grep -v '^/\.$' | tr '\n' ' ')"
rec systemd_units "$(ls /lib/systemd/system /usr/lib/systemd/system 2>/dev/null | grep -i -E 'binlog|pbs' | tr '\n' ' ')"
rec pbs_user "$(getent passwd | grep -i -E 'binlog|pbs' | cut -d: -f1 | tr '\n' ' ')"
cd /tmp
rec sample_config_list "$(timeout 30 binlog_server list /etc/percona-binlog-server/main_config.json 2>&1 | tail -3)"
rec sample_config_fetch "$(timeout 30 binlog_server fetch /etc/percona-binlog-server/main_config.json 2>&1 | tail -3; ls /tmp/binsrv.log >/dev/null 2>&1 && tail -2 /tmp/binsrv.log)"
rm -f /tmp/binsrv.log

# a real fetch against Percona Server 8.4 in the same container
if [ "$FAMILY" = deb ]; then
  apt-get install -y -q percona-server-server >/dev/null 2>&1; rc=$?
else
  dnf -y -q install percona-server-server >/dev/null 2>&1; rc=$?
fi
rec ps_install "rc=$rc"
systemctl start mysql 2>/dev/null || systemctl start mysqld 2>/dev/null
for i in $(seq 1 60); do mysqladmin ping >/dev/null 2>&1 && break; mysqladmin -uroot ping >/dev/null 2>&1 && break; sleep 2; done
ROOTPW=""
if [ -f /var/log/mysqld.log ] && ! mysql -uroot -e 'select 1' >/dev/null 2>&1; then
  ROOTPW=$(grep -m1 'temporary password' /var/log/mysqld.log | awk '{print $NF}')
  mysql -uroot -p"$ROOTPW" --connect-expired-password -e "ALTER USER root@localhost IDENTIFIED BY 'Root_pass1!'" >/dev/null 2>&1
  ROOTPW='Root_pass1!'
fi
M() { if [ -n "$ROOTPW" ]; then mysql -uroot -p"$ROOTPW" "$@"; else mysql -uroot "$@"; fi; }
M -e "CREATE USER 'pbs'@'%' IDENTIFIED WITH caching_sha2_password BY 'Pbs_pass1!'; GRANT REPLICATION SLAVE, REPLICATION CLIENT ON *.* TO 'pbs'@'%';
 CREATE DATABASE t; CREATE TABLE t.a (id INT PRIMARY KEY, v VARCHAR(100)); INSERT INTO t.a VALUES (1,'one'),(2,'two'); FLUSH BINARY LOGS; INSERT INTO t.a VALUES (3,'three');" 2>&1 | tail -2
rec mysql_version "$(M -N -e 'select @@version, @@gtid_mode, @@log_bin_basename' 2>&1)"
BASE=$(basename "$(M -N -e 'select @@log_bin_basename' 2>/dev/null)")
mkdir -p /var/lib/pbs-test/storage /var/lib/pbs-test/ls /var/lib/pbs-test/tel
for MODE in position gtid; do
  rm -rf /var/lib/pbs-test/storage/* /var/lib/pbs-test/*.log
  if [ $MODE = gtid ]; then
    if [ "$(M -N -e 'select @@gtid_mode' 2>/dev/null)" != ON ]; then rec fetch_gtid "skipped: gtid_mode OFF"; continue; fi
    REWRITE=", \"rewrite\": {\"base_file_name\": \"$BASE\", \"file_size\": \"1M\"}"
  else REWRITE=""; fi
  cat >/var/lib/pbs-test/c.json <<EOF
{"instance": {"local_settings_path": "/var/lib/pbs-test/ls"},
 "logger": {"level": "info", "file": "/var/lib/pbs-test/binsrv.log"},
 "connection": {"host": "127.0.0.1", "port": 3306, "user": "pbs", "password": "Pbs_pass1!",
   "connect_timeout": 20, "read_timeout": 60, "write_timeout": 60},
 "replication": {"server_id": 4242, "idle_time": 1, "verify_checksum": true, "mode": "$MODE"$REWRITE},
 "replication_source": {"port": 3307, "server_id": 142, "server_uuid": "00000000-0000-0000-0000-00000000008e",
   "read_timeout": 60, "write_timeout": 60, "require_secure_transport": false,
   "authentication": {"user": "unused", "password": "unused", "plugin": "caching_sha2_password"}},
 "storage": {"backend": "file", "uri": "file:///var/lib/pbs-test/storage"},
 "telemetry": {"path": "/var/lib/pbs-test/tel"}}
EOF
  out=$(timeout 120 binlog_server fetch /var/lib/pbs-test/c.json 2>&1); rc=$?
  rec fetch_$MODE "rc=$rc $(grep -E 'error|success' /var/lib/pbs-test/binsrv.log | tail -2)"
  rec list_$MODE "$(binlog_server list /var/lib/pbs-test/c.json 2>&1 | head -c 400)"
  rec mysqlbinlog_inserts_$MODE "$(for f in $(sed 's|.*/||' /var/lib/pbs-test/storage/binlog.index); do mysqlbinlog -v /var/lib/pbs-test/storage/$f; done 2>&1 | grep -c '^### INSERT')"
  rec fetch_debug_$MODE "$(timeout 120 binlog_server-debug fetch /var/lib/pbs-test/c.json >/dev/null 2>&1; echo rc=$?)"
done

# remove / purge: a changed config and the storage
sed -i 's/"server_id": 42,/"server_id": 43,/' /etc/percona-binlog-server/main_config.json
if [ "$FAMILY" = deb ]; then
  apt-get remove -y -q percona-binlog-server >/dev/null 2>&1
  rec after_remove "config $(test -f /etc/percona-binlog-server/main_config.json && grep -c '\"server_id\": 43' /etc/percona-binlog-server/main_config.json || echo missing), storage files $(ls /var/lib/pbs-test/storage | wc -l)"
  apt-get install -y -q "$PKG" >/dev/null 2>&1
  rec reinstall_keeps_changed_config "$(grep -c '\"server_id\": 43' /etc/percona-binlog-server/main_config.json)"
  apt-get purge -y -q percona-binlog-server >/dev/null 2>&1
  rec after_purge "config $(test -e /etc/percona-binlog-server/main_config.json && echo present || echo gone), dir $(test -d /etc/percona-binlog-server && echo present || echo gone), storage files $(ls /var/lib/pbs-test/storage | wc -l)"
else
  dnf -y -q remove percona-binlog-server >/dev/null 2>&1
  rec after_remove "$(ls /etc/percona-binlog-server/ 2>&1 | tr '\n' ' '), storage files $(ls /var/lib/pbs-test/storage | wc -l)"
fi
rec verdict done
