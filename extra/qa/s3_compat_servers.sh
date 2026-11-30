#!/bin/bash
# Copyright (c) 2026 Percona and/or its affiliates.
#
# This program is free software; you can redistribute it and/or modify
# it under the terms of the GNU General Public License, version 2.0,
# as published by the Free Software Foundation.
#
# This program is distributed in the hope that it will be useful,
# but WITHOUT ANY WARRANTY; without even the implied warranty of
# MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE.  See the
# GNU General Public License, version 2.0, for more details.
#
# You should have received a copy of the GNU General Public License
# along with this program; if not, write to the Free Software
# Foundation, Inc., 51 Franklin St, Fifth Floor, Boston, MA 02110-1301  USA

# Starts / stops S3-compatible servers other than the Versity gateway for
# s3_compat_test.py, each single-node on local disk, listening on 127.0.0.1
# only, with throwaway credentials. Everything lives under $S3COMPAT
# (default ~/ws/s3compat): binaries in bin/, data in <server>/, logs in
# <server>.log.
#
#   s3_compat_servers.sh install              download / build the binaries
#   s3_compat_servers.sh start  minio|garage|seaweedfs [region]
#   s3_compat_servers.sh stop   minio|garage|seaweedfs|all
#   s3_compat_servers.sh wipe   minio|garage|seaweedfs   (stop + delete data)
#   s3_compat_servers.sh env    minio|garage|seaweedfs   (print endpoint etc.)
#   s3_compat_servers.sh mount  minio|garage|seaweedfs   (rclone FUSE mount of
#       the bucket at $S3COMPAT/mnt/<server>, for the harnesses that read the
#       objects as files: pass it as --s3-bucket-dir)
#   s3_compat_servers.sh umount minio|garage|seaweedfs
#
# Endpoints: MinIO 127.0.0.1:9100, Garage 127.0.0.1:3900, SeaweedFS
# 127.0.0.1:8333; bucket 'pbs-compat'. MinIO and SeaweedFS use the access
# key / secret of the nightly's Versity gateway; Garage only accepts keys of
# its own format (GK + 24 hex digits, 64 hex digits), see GARAGE_KEY below.
# Garage's region defaults to 'garage' (as in its documentation); pass
# 'us-east-1' as the region to make it match what binlog_server signs with.
set -u
S3COMPAT=${S3COMPAT:-$HOME/ws/s3compat}
BUCKET=pbs-compat
ACCESS=pbsaccesskey
SECRET='pbs/secret+key=1'
GARAGE_KEY=GK0123456789abcdef01234567
GARAGE_SECRET=0123456789abcdef0123456789abcdef0123456789abcdef0123456789abcdef
MINIO_VERSION=RELEASE.2025-10-15T17-29-55Z
GO_VERSION=go1.27.4
GARAGE_VERSION=v2.5.0
SEAWEEDFS_VERSION=4.54
RCLONE_VERSION=v1.76.0
AWS="$HOME/ws/s3/bin/aws"
BIN=$S3COMPAT/bin

die() { echo "s3_compat_servers.sh: $*" >&2; exit 1; }

endpoint_of() {
  case $1 in
    minio) echo 127.0.0.1:9100 ;;
    garage) echo 127.0.0.1:3900 ;;
    seaweedfs) echo 127.0.0.1:8333 ;;
    *) die "unknown server $1" ;;
  esac
}
keys_of() {
  if [ "$1" = garage ]; then echo "$GARAGE_KEY $GARAGE_SECRET"
  else echo "$ACCESS $SECRET"; fi
}
region_of() {
  if [ "$1" = garage ] && [ -f "$S3COMPAT/garage/region" ]; then
    cat "$S3COMPAT/garage/region"
  else echo us-east-1; fi
}

aws_s3() {  # aws_s3 <server> <args...>
  local server=$1; shift
  read -r key secret <<< "$(keys_of "$server")"
  AWS_ACCESS_KEY_ID=$key AWS_SECRET_ACCESS_KEY=$secret \
    AWS_EC2_METADATA_DISABLED=true \
    "$AWS" --endpoint-url "http://$(endpoint_of "$server")" \
    --region "$(region_of "$server")" "$@"
}

wait_port() {  # wait_port host:port seconds
  local deadline=$((SECONDS + $2))
  while [ $SECONDS -lt $deadline ]; do
    curl -s -o /dev/null --max-time 2 "http://$1/" && return 0
    sleep 0.5
  done
  return 1
}

install() {
  set -e
  mkdir -p "$BIN" "$S3COMPAT/dl" "$S3COMPAT/src"
  cd "$S3COMPAT/dl"
  # MinIO publishes no binaries any more (dl.min.io answers 410) and its
  # repository is archived: build the last release from source
  if [ ! -x "$BIN/minio" ]; then
    curl -sSfL -o go.tgz "https://go.dev/dl/$GO_VERSION.linux-amd64.tar.gz"
    curl -sSfL -o minio-src.tgz \
      "https://github.com/minio/minio/archive/refs/tags/$MINIO_VERSION.tar.gz"
    tar -C ../src -xzf go.tgz
    tar -C ../src -xzf minio-src.tgz
    (cd "../src/minio-$MINIO_VERSION" &&
     PATH=$S3COMPAT/src/go/bin:$PATH GOPATH=$S3COMPAT/gopath \
     GOCACHE=$S3COMPAT/gocache GOTOOLCHAIN=local CGO_ENABLED=0 \
     go build -trimpath -ldflags "-s -w -X github.com/minio/minio/cmd.ReleaseTag=$MINIO_VERSION" \
       -o "$BIN/minio" .)
  fi
  if [ ! -x "$BIN/garage" ]; then
    curl -sSfL -o garage \
      "https://garagehq.deuxfleurs.fr/_releases/$GARAGE_VERSION/x86_64-unknown-linux-musl/garage"
    install -m 755 garage "$BIN/garage"
  fi
  if [ ! -x "$BIN/weed" ]; then
    curl -sSfL -o weed.tgz \
      "https://github.com/seaweedfs/seaweedfs/releases/download/$SEAWEEDFS_VERSION/linux_amd64.tar.gz"
    mkdir -p ../src/weed && tar -C ../src/weed -xzf weed.tgz
    install -m 755 ../src/weed/weed "$BIN/weed"
  fi
  if [ ! -x "$BIN/rclone" ]; then
    curl -sSfL -o rclone.zip \
      "https://github.com/rclone/rclone/releases/download/$RCLONE_VERSION/rclone-$RCLONE_VERSION-linux-amd64.zip"
    python3 -c "import zipfile,sys; zipfile.ZipFile(sys.argv[1]).extractall(sys.argv[2])" \
      rclone.zip ../src
    install -m 755 "../src/rclone-$RCLONE_VERSION-linux-amd64/rclone" "$BIN/rclone"
  fi
  "$BIN/minio" --version | head -1
  "$BIN/garage" --version | head -1
  "$BIN/weed" version | head -1
  "$BIN/rclone" version | head -1
}

start_minio() {
  mkdir -p "$S3COMPAT/minio/data"
  MINIO_ROOT_USER=$ACCESS MINIO_ROOT_PASSWORD=$SECRET \
    MINIO_BROWSER=off MINIO_UPDATE=off MINIO_CI_CD=1 \
    nohup "$BIN/minio" server --address 127.0.0.1:9100 \
    --console-address 127.0.0.1:9101 "$S3COMPAT/minio/data" \
    > "$S3COMPAT/minio.log" 2>&1 < /dev/null &
  echo $! > "$S3COMPAT/minio.pid"
}

start_garage() {
  local region=${1:-garage}
  local dir=$S3COMPAT/garage
  mkdir -p "$dir/meta" "$dir/data"
  echo "$region" > "$dir/region"
  cat > "$dir/garage.toml" <<EOF
metadata_dir = "$dir/meta"
data_dir = "$dir/data"
db_engine = "sqlite"
replication_factor = 1
rpc_bind_addr = "127.0.0.1:3901"
rpc_public_addr = "127.0.0.1:3901"
rpc_secret = "$(printf '%064d' 7)"

[s3_api]
s3_region = "$region"
api_bind_addr = "127.0.0.1:3900"
root_domain = ".s3.garage.localhost"

[admin]
api_bind_addr = "127.0.0.1:3903"
EOF
  nohup "$BIN/garage" -c "$dir/garage.toml" server \
    > "$S3COMPAT/garage.log" 2>&1 < /dev/null &
  echo $! > "$S3COMPAT/garage.pid"
  sleep 2
  local garage=("$BIN/garage" -c "$dir/garage.toml")
  if ! "${garage[@]}" layout show 2>/dev/null | grep -q "Current cluster layout version: [1-9]"; then
    local node
    node=$("${garage[@]}" node id -q 2>/dev/null | cut -d@ -f1)
    "${garage[@]}" layout assign -z dc1 -c 10G "$node" >/dev/null
    "${garage[@]}" layout apply --version 1 >/dev/null
  fi
  "${garage[@]}" key info pbs >/dev/null 2>&1 ||
    "${garage[@]}" key import --yes -n pbs "$GARAGE_KEY" "$GARAGE_SECRET" >/dev/null
  "${garage[@]}" bucket info "$BUCKET" >/dev/null 2>&1 ||
    "${garage[@]}" bucket create "$BUCKET" >/dev/null
  "${garage[@]}" bucket allow --read --write --owner "$BUCKET" --key pbs >/dev/null
}

start_seaweedfs() {
  local dir=$S3COMPAT/seaweedfs
  mkdir -p "$dir/data"
  cat > "$dir/s3.json" <<EOF
{"identities": [{"name": "pbs",
  "credentials": [{"accessKey": "$ACCESS", "secretKey": "$SECRET"}],
  "actions": ["Admin", "Read", "Write", "List", "Tagging"]}]}
EOF
  nohup "$BIN/weed" server -dir="$dir/data" -ip=127.0.0.1 -ip.bind=127.0.0.1 \
    -master.port=19333 -volume.port=18080 -filer.port=18888 \
    -master.volumeSizeLimitMB=1024 -volume.max=20 \
    -s3 -s3.port=8333 -s3.config="$dir/s3.json" \
    > "$S3COMPAT/seaweedfs.log" 2>&1 < /dev/null &
  echo $! > "$S3COMPAT/seaweedfs.pid"
}

start() {
  local server=$1
  local endpoint
  endpoint=$(endpoint_of "$server")
  if curl -s -o /dev/null --max-time 2 "http://$endpoint/"; then
    echo "$server already listening on $endpoint"
  else
    "start_$server" "${2:-}"
    wait_port "$endpoint" 60 || die "$server did not start, see $S3COMPAT/$server.log"
  fi
  if [ "$server" != garage ]; then
    # SeaweedFS needs a moment before it accepts bucket creation
    for _ in $(seq 1 30); do
      out=$(aws_s3 "$server" s3api create-bucket --bucket "$BUCKET" 2>&1) && break
      echo "$out" | grep -q -E "BucketAlreadyOwnedByYou|BucketAlreadyExists" && break
      sleep 1
    done
  fi
  aws_s3 "$server" s3api head-bucket --bucket "$BUCKET" ||
    die "bucket $BUCKET not reachable on $server"
  echo "$server ready on $endpoint, bucket $BUCKET, region $(region_of "$server")"
}

stop() {
  local server=$1
  umount_bucket "$server" 2>/dev/null
  local pidfile=$S3COMPAT/$server.pid
  [ -f "$pidfile" ] || return 0
  local pid
  pid=$(cat "$pidfile")
  if kill "$pid" 2>/dev/null; then
    for _ in $(seq 1 40); do kill -0 "$pid" 2>/dev/null || break; sleep 0.5; done
    kill -9 "$pid" 2>/dev/null
  fi
  rm -f "$pidfile"
  echo "$server stopped"
}

mount_bucket() {
  local server=$1
  local mnt=$S3COMPAT/mnt/$server
  mkdir -p "$mnt"
  mountpoint -q "$mnt" && { echo "$mnt"; return 0; }
  read -r key secret <<< "$(keys_of "$server")"
  local provider=Other
  [ "$server" = minio ] && provider=Minio
  [ "$server" = seaweedfs ] && provider=SeaweedFS
  RCLONE_CONFIG_S3C_TYPE=s3 RCLONE_CONFIG_S3C_PROVIDER=$provider \
    RCLONE_CONFIG_S3C_ENDPOINT="http://$(endpoint_of "$server")" \
    RCLONE_CONFIG_S3C_REGION="$(region_of "$server")" \
    RCLONE_CONFIG_S3C_ACCESS_KEY_ID=$key RCLONE_CONFIG_S3C_SECRET_ACCESS_KEY=$secret \
    RCLONE_CONFIG_S3C_FORCE_PATH_STYLE=true \
    "$BIN/rclone" mount "s3c:$BUCKET" "$mnt" --daemon \
    --dir-cache-time 0s --attr-timeout 0s --vfs-cache-mode off \
    --no-modtime --log-file "$S3COMPAT/rclone-$server.log" \
    > /dev/null 2>&1 < /dev/null ||
    die "rclone mount failed"
  echo "$mnt"
}

umount_bucket() {
  local mnt=$S3COMPAT/mnt/$1
  mountpoint -q "$mnt" && fusermount3 -u "$mnt"
  return 0
}

command=${1:-}
server=${2:-}
case $command in
  install) install ;;
  start) start "$server" "${3:-}" ;;
  stop)
    if [ "$server" = all ]; then
      for s in minio garage seaweedfs; do stop "$s"; done
    else stop "$server"; fi ;;
  wipe) stop "$server"; rm -rf "${S3COMPAT:?}/$server" ;;
  env)
    read -r key secret <<< "$(keys_of "$server")"
    echo "endpoint=$(endpoint_of "$server") bucket=$BUCKET region=$(region_of "$server")"
    echo "access_key=$key secret_key=$secret" ;;
  mount) mount_bucket "$server" ;;
  umount) umount_bucket "$server" ;;
  *) sed -n '17,40p' "$0"; exit 2 ;;
esac
