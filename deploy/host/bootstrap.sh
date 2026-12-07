#!/bin/sh
# One-time (idempotent) host setup for the demo stack, run as root over SSM from the release
# bundle (Plan 3d Task 8): Docker, the pinned Compose plugin (checksum-verified), the retained
# data volume at /srv/receptionist, and the systemd unit. Writes no secrets: those are fetched
# into /run/receptionist at every start (write-secrets.sh). RECEPTIONIST_ROOT prefixes every
# path, for tests only.
set -eu
ROOT="${RECEPTIONIST_ROOT:-}"
BUNDLE_DIR="$(cd "$(dirname "$0")" && pwd)"
COMPOSE_VERSION="v2.39.4"
COMPOSE_SHA256="7af95166a730b87e172d4fc9aefea8725d3c6c7327d59149267b452114ddb7d4"
COMPOSE_URL="https://github.com/docker/compose/releases/download/${COMPOSE_VERSION}/docker-compose-linux-x86_64"
PLUGIN="$ROOT/usr/local/lib/docker/cli-plugins/docker-compose"
DATA_DEVICE="${DATA_DEVICE:-/dev/sdf}"
DATA_LABEL="receptionist"
DATA_DIR="$ROOT/srv/receptionist"
UNIT="$ROOT/etc/systemd/system/receptionist.service"

log() { echo "bootstrap: $*"; }
fail() { echo "bootstrap: $*" >&2; exit 1; }

if [ -z "$ROOT" ] && [ "$(id -u)" != "0" ]; then fail "run as root (over SSM)"; fi

# 1. Docker from the distribution (Amazon Linux 2023).
if ! command -v docker > /dev/null 2>&1; then
  log "installing docker"
  dnf install -y docker > /dev/null
fi
systemctl enable --now docker > /dev/null

# 2. The pinned Compose plugin, verified before it is installed.
if [ ! -x "$PLUGIN" ] || [ "$(sha256sum "$PLUGIN" | cut -d' ' -f1)" != "$COMPOSE_SHA256" ]; then
  log "installing docker compose ${COMPOSE_VERSION}"
  download="$(mktemp)"
  curl -fsSL --retry 3 -o "$download" "$COMPOSE_URL"
  actual="$(sha256sum "$download" | cut -d' ' -f1)"
  if [ "$actual" != "$COMPOSE_SHA256" ]; then
    rm -f "$download"
    fail "docker compose checksum mismatch (expected ${COMPOSE_SHA256}); not installed"
  fi
  mkdir -p "$(dirname "$PLUGIN")"
  install -m 0755 "$download" "$PLUGIN"
  rm -f "$download"
fi

# 3. The retained data volume (certificates, releases): formatted only when blank.
for _ in $(seq 1 30); do [ -e "$ROOT$DATA_DEVICE" ] && break; sleep 2; done
[ -e "$ROOT$DATA_DEVICE" ] || fail "data volume $DATA_DEVICE not attached"
if ! blkid "$ROOT$DATA_DEVICE" > /dev/null 2>&1; then
  log "formatting the blank data volume"
  mkfs.ext4 -q -L "$DATA_LABEL" "$ROOT$DATA_DEVICE"
fi
# Recover the truncated label written by the initial prototype bootstrap, without
# formatting or losing an existing filesystem.
if [ "$(blkid -s LABEL -o value "$ROOT$DATA_DEVICE")" = "receptionist-dat" ]; then
  e2label "$ROOT$DATA_DEVICE" "$DATA_LABEL"
fi
mkdir -p "$DATA_DIR"
if grep -q '^LABEL=receptionist-data /srv/receptionist ' "$ROOT/etc/fstab"; then
  sed -i 's/^LABEL=receptionist-data /LABEL=receptionist /' "$ROOT/etc/fstab"
fi
if ! grep -q "LABEL=$DATA_LABEL" "$ROOT/etc/fstab"; then
  echo "LABEL=$DATA_LABEL /srv/receptionist ext4 defaults,nofail 0 2" >> "$ROOT/etc/fstab"
fi
mountpoint -q "$DATA_DIR" || mount "$DATA_DIR"
mountpoint -q "$DATA_DIR" || fail "data volume did not mount at $DATA_DIR"
mkdir -p "$DATA_DIR/releases"
chmod 0755 "$DATA_DIR" "$DATA_DIR/releases"

# 4. The systemd unit (enabled; the release step starts it).
mkdir -p "$(dirname "$UNIT")"
install -m 0644 "$BUNDLE_DIR/receptionist.service" "$UNIT"
systemctl daemon-reload
systemctl enable receptionist.service > /dev/null
log "done"
