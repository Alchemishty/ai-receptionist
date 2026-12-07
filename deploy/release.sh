#!/bin/sh
# Build/push an immutable image and deliver a nonsecret host bundle over S3 + SSM.
set -eu
exec python3 "$(dirname "$0")/release.py" "$@"
