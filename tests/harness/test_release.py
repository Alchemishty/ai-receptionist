"""Release packaging and host migration failure checks; no AWS calls or resources."""

import argparse
import importlib.util
import json
import os
from pathlib import Path
import subprocess
import sys
import tarfile
import tempfile
import unittest
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "deploy"))
spec = importlib.util.spec_from_file_location("release", ROOT / "deploy/release.py")
release = importlib.util.module_from_spec(spec)
spec.loader.exec_module(release)


class ReleaseTests(unittest.TestCase):
    def args(self):
        return argparse.Namespace(repository="123456789012.dkr.ecr.ap-south-1.amazonaws.com/demo",
                                  hostname="api.example.com", region="ap-south-1",
                                  secret_arn="arn:aws:secretsmanager:ap-south-1:123456789012:secret:demo",
                                  bucket="demo-releases", instance_id="i-123456", image_digest=None)

    def test_bundle_is_an_allowlist_with_release_identity(self):
        """Guards against accidentally archiving credentials, source, or mutable image tags."""
        with tempfile.TemporaryDirectory() as scratch:
            directory = Path(scratch) / "bundle"
            directory.mkdir()
            digest = "sha256:" + "a" * 64
            archive = release.bundle(self.args(), directory, digest)
            with tarfile.open(archive) as packed:
                names = {n.removeprefix("./") for n in packed.getnames() if n not in (".", "./host")}
            self.assertEqual(names, {"compose.yml", "Caddyfile", "release.env", "manifest.json",
                                     "host/bootstrap.sh", "host/receptionist.service",
                                     "host/write-secrets.sh", "host/fetch-secrets.py", "host/release.sh"})
            self.assertIn("@" + digest, (directory / "release.env").read_text())
            self.assertEqual(json.loads((directory / "manifest.json").read_text())["image_digest"], digest)

    def test_remote_checks_bundle_before_executing_it(self):
        """Guards against running a corrupt bundle or embedding secret values in SSM."""
        command = release.remote_command(self.args(), "releases/123-abc/bundle.tar.gz", "a" * 64)
        self.assertLess(command.index("sha256sum -c"), command.index("tar -xzf"))
        self.assertLess(command.index("bootstrap.sh"), command.index('sh "$destination/host/release.sh"'))
        self.assertNotIn("get-secret-value", command)
        subprocess.run(["sh", "-n"], input=command, text=True, check=True)

    def test_ssm_failure_is_not_reported_as_success(self):
        """Guards against a failed migration command being called a successful deployment."""
        args = self.args()
        args.image_digest = "sha256:" + "a" * 64
        def fake_run(*command):
            if "send-command" in command:
                return "command-1"
            if "list-command-invocations" in command:
                return json.dumps({"CommandInvocations": [{"Status": "Failed"}]})
            return ""
        with patch.object(release, "run", side_effect=fake_run), self.assertRaisesRegex(RuntimeError, "command-1: Failed"):
            release.release(args)

    def host_run(self, fail_migration):
        with tempfile.TemporaryDirectory() as scratch:
            path = Path(scratch)
            (path / "run").mkdir()
            (path / "srv/receptionist").mkdir(parents=True)
            bundle = path / "bundle"
            (bundle / "host").mkdir(parents=True)
            (bundle / "host/write-secrets.sh").write_text("exit 0\n")
            (bundle / "release.env").write_text("AWS_REGION=ap-south-1\nRECEPTIONIST_IMAGE=registry/demo@sha256:aaa\n")
            commands = path / "commands"
            bindir = path / "bin"
            bindir.mkdir()
            for name in ("aws", "docker", "systemctl", "mv"):
                stub = bindir / name
                text = f'#!/bin/sh\necho "{name} $*" >> "{commands}"\n'
                if name == "docker" and fail_migration:
                    text += 'case "$*" in *"run --rm --no-deps migrate") exit 1;; esac\n'
                stub.write_text(text + "exit 0\n")
                stub.chmod(0o755)
            env = {**os.environ, "PATH": f"{bindir}:{os.environ['PATH']}",
                   "RECEPTIONIST_ROOT": scratch, "RECEPTIONIST_RUN_DIR": str(path / "run")}
            result = subprocess.run(["sh", str(ROOT / "deploy/host/release.sh"), str(bundle)],
                                    env=env, capture_output=True, text=True)
            return result, commands.read_text()

    def test_failing_migration_never_reopens_starts(self):
        """Guards against reopening the API or workers after a migration failure."""
        result, calls = self.host_run(True)
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("systemctl stop receptionist.service", calls)
        self.assertNotIn("systemctl start receptionist.service", calls)

    def test_success_checks_schema_before_start_and_readiness_after(self):
        """Guards against starting workers without schema validation or skipping readiness."""
        result, calls = self.host_run(False)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertLess(calls.index("receptionist-migrate --check"), calls.index("systemctl start"))
        self.assertIn("/api/ready", calls)


if __name__ == "__main__":
    unittest.main()
