#!/usr/bin/env python3
"""Write each service's env file from the application secret (Plan 3d, run by the host as
root before every start). The secret is a JSON object:

  {"common": {...}, "migrate": {...}, "api": {...}, "jobs": {...}, "voice": {...},
   "database_ca_pem": "-----BEGIN CERTIFICATE-----..."}

Each service file = common + its own keys, written 0600 under RUN_DIR (a tmpfs) along with
the CA. Values are never printed; errors name keys only. Reads the secret JSON from stdin
(the host pipes `aws secretsmanager get-secret-value`), so this script never calls AWS.
Usage: fetch-secrets.py RUN_DIR < secret.json
"""

from __future__ import annotations

import json
import os
import re
import sys
from pathlib import Path

SERVICES = ("migrate", "api", "jobs", "voice")
REQUIRED_COMMON = ("APP_ENV", "DATABASE_URL")
_NAME = re.compile(r"[A-Z][A-Z0-9_]*")


def _env_lines(values: dict[str, object], where: str) -> list[str]:
    lines = []
    for key, value in values.items():
        if not _NAME.fullmatch(key):
            raise ValueError(f"{where}: invalid variable name {key!r}")
        if not isinstance(value, str) or "\n" in value:
            raise ValueError(f"{where}.{key}: must be a single-line string")
        lines.append(f"{key}={value}")
    return lines


def _write_private(path: Path, text: str) -> None:
    descriptor = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(descriptor, "w") as handle:
        handle.write(text)
    os.chmod(path, 0o600)


def write_env_files(secret: dict[str, object], run_dir: Path) -> list[Path]:
    common = secret.get("common")
    if not isinstance(common, dict):
        raise ValueError("secret: missing object 'common'")
    missing = [key for key in REQUIRED_COMMON if key not in common]
    if missing:
        raise ValueError(f"secret.common: missing {', '.join(missing)}")
    ca = secret.get("database_ca_pem")
    if not isinstance(ca, str) or "BEGIN CERTIFICATE" not in ca:
        raise ValueError("secret: 'database_ca_pem' must hold a PEM certificate")
    run_dir.mkdir(mode=0o700, parents=True, exist_ok=True)
    os.chmod(run_dir, 0o700)
    written = []
    for service in SERVICES:
        own = secret.get(service, {})
        if not isinstance(own, dict):
            raise ValueError(f"secret.{service}: must be an object")
        lines = _env_lines(common, "secret.common") + _env_lines(own, f"secret.{service}")
        path = run_dir / f"{service}.env"
        _write_private(path, "\n".join(lines) + "\n")
        written.append(path)
    ca_path = run_dir / "database-ca.pem"
    _write_private(ca_path, ca if ca.endswith("\n") else ca + "\n")
    os.chmod(ca_path, 0o644)  # a public certificate; read by the containers' non-root user
    return [*written, ca_path]


def main(argv: list[str]) -> int:
    if len(argv) != 2:
        print("usage: fetch-secrets.py RUN_DIR < secret.json", file=sys.stderr)
        return 2
    try:
        secret = json.loads(sys.stdin.read())
        if not isinstance(secret, dict):
            raise ValueError("secret: expected a JSON object")
        written = write_env_files(secret, Path(argv[1]))
    except (ValueError, json.JSONDecodeError) as error:
        message = str(error) if isinstance(error, ValueError) else "secret: not valid JSON"
        print(f"fetch-secrets: {message}", file=sys.stderr)
        return 1
    print(f"fetch-secrets: wrote {len(written)} files")  # names only, never values
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv))
