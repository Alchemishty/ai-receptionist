#!/bin/sh
# Run as root over SSM. The bundle contains only validated nonsecret settings.
set -eu
release_dir="${1:?usage: release.sh /srv/receptionist/releases/RELEASE}"
stack_root="${RECEPTIONIST_ROOT:-}/srv/receptionist"
run_dir="${RECEPTIONIST_RUN_DIR:-/run}"
cd "$release_dir"
set -a
. ./release.env
set +a
export RECEPTIONIST_ENV_DIR="$run_dir/receptionist" DATABASE_CA_FILE="$run_dir/receptionist/database-ca.pem"
umask 077
export DOCKER_CONFIG
DOCKER_CONFIG=$(mktemp -d "$run_dir/receptionist-docker.XXXXXX")
trap 'rm -rf "$DOCKER_CONFIG"' EXIT
registry=${RECEPTIONIST_IMAGE%%/*}
aws ecr get-login-password --region "$AWS_REGION" | docker login --username AWS --password-stdin "$registry" >/dev/null
sh ./host/write-secrets.sh
# Validate the configured voice drain against Docker's fixed grace before interrupting calls.
docker compose -p receptionist -f compose.yml run --rm --no-deps --entrypoint python voice -c \
 'import os; drain=float(os.environ.get("VOICE_DRAIN_SECONDS", "630")); assert 0 < drain <= 630, "VOICE_DRAIN_SECONDS must be <= 630 for the 660 s Compose grace"'
docker compose -p receptionist -f compose.yml pull >/dev/null
# Stop all old processes before changing schema. Failed migrations leave all starts closed.
systemctl stop receptionist.service
if [ -e "$stack_root/current/compose.yml" ]; then
  docker compose -p receptionist -f "$stack_root/current/compose.yml" down
fi
docker compose -p receptionist -f compose.yml run --rm --no-deps migrate
# Exact schema check prevents a rollback image from reopening against a newer database.
docker compose -p receptionist -f compose.yml run --rm --no-deps migrate receptionist-migrate --check
ln -s "$release_dir" "$stack_root/current.next"
mv -Tf "$stack_root/current.next" "$stack_root/current"
systemctl reset-failed receptionist.service
systemctl start receptionist.service
for attempt in $(seq 1 120); do
  if docker compose -p receptionist -f compose.yml exec -T api python -c \
    'import urllib.request; urllib.request.urlopen("http://127.0.0.1:8000/api/ready", timeout=3)' >/dev/null 2>&1; then
    echo "release: database and schema ready"
    exit 0
  fi
  sleep 2
done
echo 'release: API readiness timed out; inspect receptionist.service and Compose logs' >&2
exit 1
