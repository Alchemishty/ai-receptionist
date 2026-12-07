#!/bin/sh
# Fetch the application secret and write per-service env files to the tmpfs (root only).
# APPLICATION_SECRET_ARN and AWS_REGION come from release.env. Values never reach the
# terminal, the journal or the disk.
set -eu
: "${APPLICATION_SECRET_ARN:?set in release.env}" "${AWS_REGION:?set in release.env}"
umask 077
aws secretsmanager get-secret-value --region "$AWS_REGION" --secret-id "$APPLICATION_SECRET_ARN" \
  --query SecretString --output text \
  | python3 "$(dirname "$0")/fetch-secrets.py" "${RECEPTIONIST_ENV_DIR:-/run/receptionist}"
