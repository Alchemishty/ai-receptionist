#!/usr/bin/env python3
"""Release manifest (Plan 3d): what a release is, without Git.

Prints JSON identifying a release: a content digest of exactly the image's build inputs (the
files `.dockerignore` lets into the build), the exact migration manifest the image expects,
a digest of the host stack's configuration (compose, Caddy), and optionally the pushed image
digest. Usage: deploy/release_manifest.py [--image-digest sha256:...] [--root REPO_ROOT]
Standard library only, so the host can run it without the agent's environment.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import re
import sys
from collections.abc import Iterable
from pathlib import Path

# The image's inputs: .dockerignore's allow-list (the build context) plus the Dockerfile,
# which Docker reads outside the context but which builds the image.
IMAGE_INPUTS = (
    "agent/Dockerfile",
    "agent/pyproject.toml",
    "agent/uv.lock",
    "agent/src",
    "db/migrations",
    "db/seed",
    "deploy/entrypoint.sh",
    "deploy/download_models.py",
)
STACK_CONFIG = ("deploy/compose.yml", "deploy/Caddyfile")
_SKIPPED_PARTS = {"__pycache__", ".DS_Store"}
_DIGEST = re.compile(r"sha256:[0-9a-f]{64}")


def _files(root: Path, entries: Iterable[str]) -> list[Path]:
    found: list[Path] = []
    for entry in entries:
        path = root / entry
        if not path.exists():
            raise FileNotFoundError(f"release input missing: {entry}")
        candidates = [path] if path.is_file() else sorted(p for p in path.rglob("*") if p.is_file())
        found += [
            p
            for p in candidates
            if not _SKIPPED_PARTS.intersection(p.relative_to(root).parts) and p.suffix != ".pyc"
        ]
    return sorted(found, key=lambda p: p.relative_to(root).as_posix())


def content_digest(root: Path, entries: Iterable[str]) -> str:
    """sha256 over (relative path, file sha256) pairs: renames and edits both change it."""
    outer = hashlib.sha256()
    for path in _files(root, entries):
        inner = hashlib.sha256(path.read_bytes()).hexdigest()
        outer.update(f"{path.relative_to(root).as_posix()}\0{inner}\n".encode())
    return f"sha256:{outer.hexdigest()}"


def migration_manifest(root: Path) -> list[str]:
    names = sorted(p.name for p in (root / "db" / "migrations").glob("*.sql"))
    if not names:
        raise FileNotFoundError("release input missing: db/migrations/*.sql")
    return names


def manifest(root: Path, image_digest: str | None) -> dict[str, object]:
    if image_digest is not None and not _DIGEST.fullmatch(image_digest):
        raise ValueError(f"image digest: expected sha256:<64 hex>, got {image_digest!r}")
    return {
        "source_digest": content_digest(root, IMAGE_INPUTS),
        "migrations": migration_manifest(root),
        "stack_config_digest": content_digest(root, STACK_CONFIG),
        "image_digest": image_digest,
    }


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--image-digest", default=None)
    parser.add_argument("--root", type=Path, default=Path(__file__).resolve().parents[1])
    args = parser.parse_args(argv)
    try:
        print(json.dumps(manifest(args.root, args.image_digest), indent=2, sort_keys=True))
    except (FileNotFoundError, ValueError) as error:
        print(f"release_manifest: {error}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
