#!/bin/sh
# Container entrypoint for every role (migrate, API, job worker, voice worker): fail loudly if
# the image is incomplete, then run the role's command. Secrets arrive only as environment
# from the host's per-service env file; nothing here reads or prints them.
set -eu
for required in /app/db/migrations /app/db/seed /app/agent/src/receptionist/brain/prompts; do
  if [ ! -d "$required" ]; then
    echo "entrypoint: missing $required in the image" >&2
    exit 64
  fi
done
if [ "$#" -eq 0 ]; then
  echo "entrypoint: no command; expected receptionist-migrate, receptionist-api serve, receptionist-worker or receptionist-voice worker" >&2
  exit 64
fi
exec "$@"
