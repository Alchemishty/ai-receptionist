#!/usr/bin/env bash
# Local production-stack smoke (Plan 3d Task 7). Usage: deploy/smoke.sh SCRATCH_DIR [VENDOR_ENV]
# Builds nothing: expects RECEPTIONIST_IMAGE (default receptionist:p3d-7). VENDOR_ENV, if given,
# is an env file with real vendor keys for the job and voice workers (else dummies: the voice
# worker then fails at LiveKit registration, which the smoke reports, not hides).
set -euo pipefail
SMOKE_DIR="$(cd "${1:?usage: smoke.sh SCRATCH_DIR [VENDOR_ENV]}" && pwd)"
VENDOR_ENV="${2:-}"
DEPLOY_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
export SMOKE_DIR RECEPTIONIST_IMAGE="${RECEPTIONIST_IMAGE:-receptionist:p3d-7}"
export RECEPTIONIST_ENV_DIR="$SMOKE_DIR/env" DATABASE_CA_FILE="$SMOKE_DIR/certs/ca.pem"
export API_HOSTNAME=localhost
COMPOSE=(docker compose -p receptionist-smoke -f "$DEPLOY_DIR/compose.yml" -f "$DEPLOY_DIR/compose.smoke.yml")
pass() { echo "PASS $*"; }
fail() { echo "FAIL $*"; exit 1; }

mkdir -p "$SMOKE_DIR/certs" "$SMOKE_DIR/env" "$SMOKE_DIR/out"
(
  cd "$SMOKE_DIR/certs"
  openssl req -x509 -newkey rsa:2048 -nodes -days 2 -subj "/CN=smoke-ca" -keyout ca.key -out ca.pem 2>/dev/null
  openssl req -newkey rsa:2048 -nodes -subj "/CN=postgres" -keyout server.key -out server.csr 2>/dev/null
  printf "subjectAltName=DNS:postgres,DNS:localhost\n" > san.ext
  openssl x509 -req -in server.csr -CA ca.pem -CAkey ca.key -CAcreateserial -days 2 -extfile san.ext -out server.crt 2>/dev/null
  chmod 644 server.key ca.pem server.crt
)
common="APP_ENV=public_demo
DATABASE_URL=postgresql://postgres:smoke@postgres:5432/postgres
DATABASE_SSL_ROOT_CERT=/run/database-ca.pem
DB_POOL_MAX_SIZE=2"
guards="DEMO_LIMITS_ENABLED=true
MAX_CONCURRENT_CALLS=2
MAX_CALL_SECONDS=600
VOICE_TICKET_TTL_SECONDS=60
VOICE_AGENT_WAIT_SECONDS=30"
dummies="ANTHROPIC_API_KEY=smoke-dummy
DEEPGRAM_API_KEY=smoke-dummy
CARTESIA_API_KEY=smoke-dummy
LIVEKIT_URL=wss://smoke.invalid
LIVEKIT_API_KEY=smoke-dummy
LIVEKIT_API_SECRET=smoke-dummy-secret-of-sufficient-length"
vendors="$dummies"
if [ -n "$VENDOR_ENV" ]; then vendors="$(grep -E '^(ANTHROPIC|DEEPGRAM|CARTESIA|LIVEKIT)_' "$VENDOR_ENV")"; fi
printf '%s\n' "$common" > "$SMOKE_DIR/env/migrate.env"
printf '%s\n%s\nWEB_ORIGIN=https://web.example\n%s\n' "$common" "$guards" "$vendors" > "$SMOKE_DIR/env/api.env"
printf '%s\n%s\n' "$common" "$vendors" > "$SMOKE_DIR/env/jobs.env"
printf '%s\n%s\n%s\n' "$common" "$guards" "$vendors" > "$SMOKE_DIR/env/voice.env"
chmod 600 "$SMOKE_DIR"/env/*.env

trap '"${COMPOSE[@]}" logs --no-color > "$SMOKE_DIR/out/compose.log" 2>&1 || true; "${COMPOSE[@]}" down -v > /dev/null 2>&1 || true' EXIT
"${COMPOSE[@]}" config --quiet && pass "compose config valid"
docker run --rm -v "$DEPLOY_DIR/Caddyfile:/etc/caddy/Caddyfile:ro" -e API_HOSTNAME=localhost \
  caddy:2.10.2-alpine@sha256:4c6e91c6ed0e2fa03efd5b44747b625fec79bc9cd06ac5235a779726618e530d \
  caddy validate --config /etc/caddy/Caddyfile --adapter caddyfile > "$SMOKE_DIR/out/caddy-validate.log" 2>&1 \
  && pass "Caddyfile valid"

# 1. Wrong (never-migrated) schema: the API refuses before any vendor work.
"${COMPOSE[@]}" up -d postgres > /dev/null 2>&1
for _ in $(seq 1 60); do "${COMPOSE[@]}" exec -T postgres pg_isready -U postgres > /dev/null 2>&1 && break; sleep 1; done
if "${COMPOSE[@]}" run --rm --no-deps api receptionist-api serve > "$SMOKE_DIR/out/wrong-schema.log" 2>&1; then
  fail "API started against an unmigrated database"
fi
grep -q "schema_migrations table is missing" "$SMOKE_DIR/out/wrong-schema.log" && pass "unmigrated schema refused before startup"

# 2. Migrate once, then all roles.
"${COMPOSE[@]}" up -d > /dev/null 2>&1
for _ in $(seq 1 120); do
  state="$(docker inspect -f '{{.State.Health.Status}}' "$("${COMPOSE[@]}" ps -q api)" 2>/dev/null || true)"
  [ "$state" = "healthy" ] && break; sleep 2
done
[ "$state" = "healthy" ] || fail "api never became healthy"
code="$(docker inspect -f '{{.State.ExitCode}}' "$("${COMPOSE[@]}" ps -aq migrate)")"
[ "$code" = "0" ] && pass "migrate exited 0 before the API started"
"${COMPOSE[@]}" logs migrate 2>/dev/null | grep -q "applied 25 migration(s)" && pass "migrate applied the release's migrations"
# The voice worker prewarms its processes, then registers with LiveKit (slow under emulation).
registered=no
for _ in $(seq 1 120); do
  if "${COMPOSE[@]}" logs voice 2>/dev/null | grep -q '"registered worker"'; then registered=yes; break; fi
  sleep 2
done
[ "$registered" = "yes" ] && pass "voice worker prewarmed and registered with LiveKit" || echo "INFO voice worker not registered (dummy LiveKit keys?)"
idle="$("${COMPOSE[@]}" logs voice 2>/dev/null | grep '"process initialized"' | grep -vc '"inference": true' || true)"
[ "$idle" = "2" ] && pass "voice worker prewarmed exactly 2 job processes" || fail "voice worker prewarmed $idle job processes, expected 2"
for role in jobs voice; do
  container="$("${COMPOSE[@]}" ps -q "$role")"
  restarts="$(docker inspect -f '{{.RestartCount}}' "$container")"
  running="$(docker inspect -f '{{.State.Running}}' "$container")"
  [ "$running" = "true" ] && [ "$restarts" = "0" ] && pass "$role running without restarts" \
    || fail "$role running=$running restarts=$restarts"
done

# 3. HTTPS and HTTP/2 through Caddy.
proto="$(curl -sk --http2 -o "$SMOKE_DIR/out/health.json" -w '%{http_version}' https://localhost:8443/api/health)"
[ "$proto" = "2" ] && grep -q '"status":"ok"' "$SMOKE_DIR/out/health.json" && pass "health over HTTPS with HTTP/2"

# 4. Seven SSE tabs over HTTP/2: hello, then an incremental change while the stream is open.
# Each line is stamped with its arrival time, so the change must arrive within seconds of the
# NOTIFY, long before the stream's 12 s end (proves unbuffered delivery, not just delivery).
for tab in 1 2 3 4 5 6 7; do
  (curl -sk --http2 -N --max-time 12 -w '\nPROTO %{http_version}\n' https://localhost:8443/api/events 2>/dev/null \
    | while IFS= read -r line; do printf '%s %s\n' "$(date +%s)" "$line"; done > "$SMOKE_DIR/out/sse-$tab.txt") &
done
sleep 4
notify_at="$(date +%s)"
"${COMPOSE[@]}" exec -T postgres psql -U postgres -qc \
  "SELECT pg_notify('ui_changed', '{\"table\": \"calls\", \"op\": \"INSERT\", \"id\": \"smoke-1\", \"call_id\": null}')" > /dev/null
wait
ok=0
for tab in 1 2 3 4 5 6 7; do
  file="$SMOKE_DIR/out/sse-$tab.txt"
  arrived="$(grep 'smoke-1' "$file" | head -1 | cut -d' ' -f1)"
  ended="$(grep 'PROTO' "$file" | cut -d' ' -f1)"
  if grep -q "event: hello" "$file" && grep -q "PROTO 2" "$file" && [ -n "$arrived" ] \
    && [ $((arrived - notify_at)) -le 3 ] && [ $((ended - arrived)) -ge 3 ]; then ok=$((ok + 1)); fi
done
[ "$ok" = "7" ] && pass "7 concurrent SSE streams over HTTP/2 received hello, and the live change within 3 s while still open" \
  || fail "only $ok/7 SSE streams received the change promptly over HTTP/2"

# 5. Reconnect after an API restart: a new stream gets hello again.
"${COMPOSE[@]}" restart api > /dev/null 2>&1
for _ in $(seq 1 60); do
  [ "$(docker inspect -f '{{.State.Health.Status}}' "$("${COMPOSE[@]}" ps -q api)")" = "healthy" ] && break; sleep 2
done
curl -sk --http2 -N --max-time 4 https://localhost:8443/api/events > "$SMOKE_DIR/out/sse-reconnect.txt" 2>/dev/null || true
grep -q "event: hello" "$SMOKE_DIR/out/sse-reconnect.txt" && pass "SSE reconnects after an API restart"
echo "SMOKE DONE"
