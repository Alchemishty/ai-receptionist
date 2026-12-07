#!/usr/bin/env python3
"""Release the demo to an existing stack. No secrets are read on the developer machine."""

from __future__ import annotations

import argparse
import hashlib
import json
import re
import shlex
import shutil
import subprocess
import sys
import sys
import tarfile
import tempfile
import time
from pathlib import Path

from release_manifest import manifest

ROOT = Path(__file__).resolve().parents[1]


def run(*args: str) -> str:
    return subprocess.check_output(args, text=True).strip()


def checked(value: str, pattern: str, name: str) -> str:
    if re.fullmatch(pattern, value) is None:
        raise ValueError(f"{name}: invalid value")
    return value


def bundle(args: argparse.Namespace, directory: Path, digest: str) -> Path:
    """An allow-list: never copy .env files, credentials, caches or the source tree."""
    for name in ("compose.yml", "Caddyfile"):
        shutil.copy2(ROOT / "deploy" / name, directory / name)
    host = directory / "host"
    host.mkdir()
    for name in ("bootstrap.sh", "receptionist.service", "write-secrets.sh", "fetch-secrets.py", "release.sh"):
        shutil.copy2(ROOT / "deploy/host" / name, host / name)
    settings = {
        "RECEPTIONIST_IMAGE": f"{args.repository}@{digest}",
        "API_HOSTNAME": args.hostname,
        "APPLICATION_SECRET_ARN": args.secret_arn,
        "AWS_REGION": args.region,
    }
    (directory / "release.env").write_text("".join(f"{key}={value}\n" for key, value in settings.items()))
    identity = manifest(ROOT, digest)
    if args.image_digest:
        # The local source did not build a rollback image; don't claim its provenance.
        identity["source_digest"] = None
        identity["migrations"] = None
    (directory / "manifest.json").write_text(json.dumps(identity, indent=2) + "\n")
    archive = directory.parent / "bundle.tar.gz"
    with tarfile.open(archive, "w:gz") as packed:
        for path in sorted(directory.rglob("*")):
            if path.is_file():
                packed.add(path, arcname=path.relative_to(directory).as_posix(), recursive=False)
    return archive


def remote_command(args: argparse.Namespace, key: str, checksum: str) -> str:
    # shlex.quote keeps all supplied values as arguments to the remote shell.
    download = shlex.join([
        "aws", "s3", "cp", f"s3://{args.bucket}/{key}", "$work/bundle.tar.gz",
        "--region", args.region, "--only-show-errors",
    ]).replace("'$work/bundle.tar.gz'", '"$work/bundle.tar.gz"')
    return "\n".join([
        "set -eu", "umask 077", 'work=$(mktemp -d /tmp/receptionist-release.XXXXXX)',
        "trap 'rm -rf \"$work\"' EXIT", download,
        f'echo "{checksum}  $work/bundle.tar.gz" | sha256sum -c -',
        'mkdir "$work/bundle"', 'tar -xzf "$work/bundle.tar.gz" -C "$work/bundle"',
        'sh "$work/bundle/host/bootstrap.sh"',
        f'destination=/srv/receptionist/releases/{key.split("/")[1]}',
        'test ! -e "$destination"', 'mv "$work/bundle" "$destination"',
        'sh "$destination/host/release.sh" "$destination"',
    ])


def release(args: argparse.Namespace) -> None:
    def aws(*command: str) -> str:
        return run("aws", "--region", args.region, *command)

    with tempfile.TemporaryDirectory(prefix="receptionist-release-") as scratch:
        scratch_path = Path(scratch)
        registry = args.repository.split("/")[0]
        if args.image_digest:
            digest = args.image_digest  # rollback/redeploy: no rebuild or tag mutation
            aws("ecr", "describe-images", "--repository-name", args.repository.split("/", 1)[1],
                "--image-ids", f"imageDigest={digest}")
        else:
            tag = "release-" + str(time.time_ns())
            image = f"{args.repository}:{tag}"
            # Docker's auth file is temporary, and the password goes through stdin only.
            auth = scratch_path / "docker"
            auth.mkdir(mode=0o700)
            password = aws("ecr", "get-login-password")
            subprocess.run(["docker", "--config", str(auth), "login", "--username", "AWS",
                            "--password-stdin", registry], input=password, text=True, check=True,
                           stdout=subprocess.DEVNULL)
            subprocess.run(["docker", "--config", str(auth), "build", "--platform", "linux/amd64",
                            "-f", str(ROOT / "agent/Dockerfile"), "-t", image, str(ROOT)], check=True)
            subprocess.run(["docker", "--config", str(auth), "push", image], check=True)
            digest = aws("ecr", "describe-images", "--repository-name", args.repository.split("/", 1)[1],
                         "--image-ids", f"imageTag={tag}", "--query", "imageDetails[0].imageDigest", "--output", "text")
        checked(digest, r"sha256:[0-9a-f]{64}", "image digest")
        directory = scratch_path / "bundle"
        directory.mkdir()
        archive = bundle(args, directory, digest)
        checksum = hashlib.sha256(archive.read_bytes()).hexdigest()
        key = f"releases/{time.time_ns()}-{checksum[:12]}/bundle.tar.gz"
        aws("s3", "cp", str(archive), f"s3://{args.bucket}/{key}", "--only-show-errors")
        parameters = scratch_path / "ssm.json"
        parameters.write_text(json.dumps({"commands": [remote_command(args, key, checksum)],
                                          "executionTimeout": ["2400"]}))
        command_id = aws("ssm", "send-command", "--instance-ids", args.instance_id,
                         "--document-name", "AWS-RunShellScript", "--parameters", f"file://{parameters}",
                         "--query", "Command.CommandId", "--output", "text")
        print(f"SSM command: {command_id}; image: {args.repository}@{digest}", flush=True)
        # The standard command-executed waiter stops after 100 seconds; initial bootstrap
        # and voice shutdown take longer. Poll with a finite deadline instead.
        deadline = time.monotonic() + 2500
        while time.monotonic() < deadline:
            invocation = json.loads(aws("ssm", "list-command-invocations", "--command-id", command_id,
                                       "--details", "--output", "json"))["CommandInvocations"]
            if invocation:
                status = invocation[0]["Status"]
                if status == "Success":
                    run("curl", "--fail", "--silent", "--show-error", "--max-time", "15",
                        "--retry", "60", "--retry-all-errors", "--retry-delay", "5",
                        "--retry-max-time", "600", f"https://{args.hostname}/api/ready")
                    print(f"Release ready: https://{args.hostname}/api/ready\nBundle: s3://{args.bucket}/{key}")
                    return
                if status not in ("Pending", "InProgress", "Delayed"):
                    raise RuntimeError(f"SSM command {command_id}: {status}; inspect SSM output; starts remain closed after migration failure")
            time.sleep(5)
        raise RuntimeError(f"SSM command {command_id}: polling timed out; inspect host before retrying")


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    for name in ("region", "instance-id", "repository", "bucket", "hostname", "secret-arn"):
        parser.add_argument(f"--{name}", required=True)
    parser.add_argument("--image-digest", help="Redeploy a previous digest instead of building (rollback)")
    args = parser.parse_args()
    try:
        checked(args.region, r"[a-z]{2}(?:-[a-z]+)+-\d", "region")
        checked(args.instance_id, r"i-[0-9a-f]+", "instance-id")
        checked(args.repository, r"\d{12}\.dkr\.ecr\.[a-z0-9-]+\.amazonaws\.com/[a-z0-9][a-z0-9/_-]*", "repository")
        checked(args.bucket, r"[a-z0-9][a-z0-9.-]{1,61}[a-z0-9]", "bucket")
        checked(args.hostname, r"[a-z0-9](?:[a-z0-9.-]*[a-z0-9])?", "hostname")
        checked(args.secret_arn, r"arn:aws:secretsmanager:[a-z0-9-]+:\d{12}:secret:[A-Za-z0-9/_+=.@-]+", "secret-arn")
        if args.image_digest:
            checked(args.image_digest, r"sha256:[0-9a-f]{64}", "image-digest")
        release(args)
    except (ValueError, RuntimeError, subprocess.CalledProcessError, OSError) as error:
        print(f"release: {error}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
