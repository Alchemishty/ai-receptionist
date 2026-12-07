"""Host scripts (Plan 3d Task 8): bootstrap.sh with stubbed system commands, and
fetch-secrets.py writing per-service env files without ever printing a value."""

import hashlib
import json
import os
import stat
import subprocess
import tempfile
import textwrap
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
HOST = ROOT / "deploy" / "host"
COMPOSE_BYTES = b"pinned compose binary"


def _stub(bin_dir: Path, name: str, body: str) -> None:
    path = bin_dir / name
    path.write_text("#!/bin/sh\n" + textwrap.dedent(body))
    path.chmod(0o755)


class BootstrapTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = Path(tempfile.mkdtemp())
        self.root = self.tmp / "root"
        (self.root / "etc").mkdir(parents=True)
        (self.root / "etc/fstab").write_text("")
        (self.root / "dev").mkdir()
        (self.root / "dev/sdf").write_text("")
        self.bin = self.tmp / "bin"
        self.bin.mkdir()
        self.log = self.tmp / "calls.log"
        log = self.log
        for name in ("dnf", "systemctl", "mkfs.ext4", "mount", "mountpoint"):
            _stub(self.bin, name, f'echo "{name} $*" >> "{log}"\n'
                  + ('exit 1\n' if name == "mountpoint" else ''))
        _stub(self.bin, "docker", "exit 0\n")
        self.mounted = self.tmp / "mounted"
        _stub(self.bin, "mountpoint", f'[ -e "{self.mounted}" ]\n')
        _stub(self.bin, "mount", f'touch "{self.mounted}"\n')
        self.formatted = self.tmp / "formatted"
        _stub(self.bin, "blkid", f'[ -e "{self.formatted}" ]\n')
        _stub(self.bin, "mkfs.ext4", f'echo "mkfs.ext4 $*" >> "{log}"; touch "{self.formatted}"\n')
        self.payload = self.tmp / "payload"
        self.payload.write_bytes(COMPOSE_BYTES)
        _stub(self.bin, "curl", f'while [ "$1" != "-o" ]; do shift; done; cp "{self.payload}" "$2"\n')
        _stub(self.bin, "sha256sum", 'python3 -c "import hashlib,sys; '
              'print(hashlib.sha256(open(sys.argv[1],\'rb\').read()).hexdigest(), sys.argv[1])" "$1"\n')
        _stub(self.bin, "aws", f'echo "aws $*" >> "{log}"\n')

    def _script(self) -> Path:
        """bootstrap.sh with the pinned checksum swapped for the stub binary's."""
        text = (HOST / "bootstrap.sh").read_text()
        pinned = hashlib.sha256(COMPOSE_BYTES).hexdigest()
        text = text.replace(
            'COMPOSE_SHA256="7af95166a730b87e172d4fc9aefea8725d3c6c7327d59149267b452114ddb7d4"',
            f'COMPOSE_SHA256="{pinned}"',
        )
        bundle = self.tmp / "bundle"
        bundle.mkdir(exist_ok=True)
        (bundle / "receptionist.service").write_text((HOST / "receptionist.service").read_text())
        script = bundle / "bootstrap.sh"
        script.write_text(text)
        script.chmod(0o755)
        return script

    def _run(self, script: Path) -> subprocess.CompletedProcess[str]:
        env = {**os.environ, "PATH": f"{self.bin}:{os.environ['PATH']}", "RECEPTIONIST_ROOT": str(self.root)}
        return subprocess.run(["sh", str(script)], capture_output=True, text=True, env=env)

    def test_bootstrap_installs_everything_and_is_idempotent(self) -> None:
        """Fails if the host misses Docker, the verified Compose plugin, the data volume
        mount or the unit, or if a second run reformats the retained data volume (losing the
        certificates)."""
        script = self._script()
        first = self._run(script)
        self.assertEqual(first.returncode, 0, first.stderr)
        plugin = self.root / "usr/local/lib/docker/cli-plugins/docker-compose"
        self.assertEqual(plugin.read_bytes(), COMPOSE_BYTES)
        self.assertTrue(plugin.stat().st_mode & stat.S_IXUSR)
        self.assertIn("LABEL=receptionist /srv/receptionist ext4 defaults,nofail 0 2",
                      (self.root / "etc/fstab").read_text())
        unit = (self.root / "etc/systemd/system/receptionist.service").read_text()
        self.assertIn("TimeoutStopSec=720", unit)
        second = self._run(script)
        self.assertEqual(second.returncode, 0, second.stderr)
        calls = self.log.read_text().splitlines()
        self.assertEqual(sum(c.startswith("mkfs.ext4") for c in calls), 1)
        self.assertEqual((self.root / "etc/fstab").read_text().count("LABEL=receptionist "), 1)
        self.assertIn("systemctl enable receptionist.service", calls)
        self.assertFalse(any(c.startswith("aws") for c in calls))  # no secret access here

    def test_volume_label_fits_ext4_and_mount_is_verified(self) -> None:
        """Guards against ext4 truncating the label and nofail silently using the root disk."""
        script = self._script()
        label = next(line.split('"')[1] for line in script.read_text().splitlines()
                     if line.startswith("DATA_LABEL="))
        self.assertLessEqual(len(label.encode()), 16)
        _stub(self.bin, "mount", "exit 0\n")  # fstab nofail can report success without mounting
        result = self._run(script)
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("data volume did not mount", result.stderr)
        self.assertFalse((self.root / "etc/systemd/system/receptionist.service").exists())

    def test_compose_checksum_mismatch_installs_nothing(self) -> None:
        """Fails if a tampered or wrong Compose download is installed instead of refused."""
        script = self._script()
        self.payload.write_bytes(b"tampered")
        result = self._run(script)
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("checksum mismatch", result.stderr)
        self.assertFalse((self.root / "usr/local/lib/docker/cli-plugins/docker-compose").exists())

    def test_missing_data_volume_fails_loudly(self) -> None:
        """Fails if a host without its data volume starts with certificates on the root disk."""
        (self.root / "dev/sdf").unlink()
        script = self._script()
        text = script.read_text().replace("seq 1 30", "seq 1 1").replace("sleep 2", "true")
        script.write_text(text)
        result = self._run(script)
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("data volume /dev/sdf not attached", result.stderr)

    def test_unit_keeps_secrets_on_tmpfs_and_outlasts_the_voice_grace(self) -> None:
        """Fails if the unit stores secrets on disk, or systemd kills the stack before the
        voice worker's 660 s stop grace (L98)."""
        unit = (HOST / "receptionist.service").read_text()
        self.assertIn("Environment=RECEPTIONIST_ENV_DIR=/run/receptionist", unit)
        self.assertIn("ExecStartPre=/srv/receptionist/current/host/write-secrets.sh", unit)
        timeout = int(next(l for l in unit.splitlines() if l.startswith("TimeoutStopSec=")).split("=")[1])
        compose = (ROOT / "deploy/compose.yml").read_text()
        self.assertIn("stop_grace_period: 660s", compose)
        self.assertGreater(timeout, 660)


SECRET = {
    "common": {"APP_ENV": "public_demo", "DATABASE_URL": "postgresql://u:SUPER-SECRET@h/db"},
    "api": {"ANTHROPIC_API_KEY": "sk-VERY-SECRET", "WEB_ORIGIN": "https://web.example"},
    "jobs": {"ANTHROPIC_API_KEY": "sk-VERY-SECRET"},
    "voice": {"DEEPGRAM_API_KEY": "dg-SECRET"},
    "database_ca_pem": "-----BEGIN CERTIFICATE-----\nMIIB\n-----END CERTIFICATE-----",
}


class FetchSecretsTests(unittest.TestCase):
    def setUp(self) -> None:
        self.run_dir = Path(tempfile.mkdtemp()) / "run"

    def _run(self, secret: object) -> subprocess.CompletedProcess[str]:
        return subprocess.run(
            ["python3", str(HOST / "fetch-secrets.py"), str(self.run_dir)],
            input=json.dumps(secret), capture_output=True, text=True,
        )

    def test_each_service_gets_common_plus_its_own_values_privately(self) -> None:
        """Fails if a service misses a value, gets another service's keys, or its env file
        or directory is readable by anyone but root."""
        result = self._run(SECRET)
        self.assertEqual(result.returncode, 0, result.stderr)
        api = (self.run_dir / "api.env").read_text().splitlines()
        self.assertEqual(api, ["APP_ENV=public_demo", "DATABASE_URL=postgresql://u:SUPER-SECRET@h/db",
                               "ANTHROPIC_API_KEY=sk-VERY-SECRET", "WEB_ORIGIN=https://web.example"])
        migrate = (self.run_dir / "migrate.env").read_text()
        self.assertNotIn("ANTHROPIC_API_KEY", migrate)
        for name in ("migrate.env", "api.env", "jobs.env", "voice.env"):
            self.assertEqual(stat.S_IMODE((self.run_dir / name).stat().st_mode), 0o600, name)
        self.assertEqual(stat.S_IMODE(self.run_dir.stat().st_mode), 0o700)
        self.assertIn("BEGIN CERTIFICATE", (self.run_dir / "database-ca.pem").read_text())

    def test_values_are_never_printed(self) -> None:
        """Fails if a secret value reaches stdout/stderr (and so SSM output or the journal)."""
        result = self._run(SECRET)
        printed = result.stdout + result.stderr
        for value in ("SUPER-SECRET", "sk-VERY-SECRET", "dg-SECRET"):
            self.assertNotIn(value, printed)
        bad = dict(SECRET, api={"bad-name": "sk-VERY-SECRET"})
        failed = self._run(bad)
        self.assertEqual(failed.returncode, 1)
        self.assertNotIn("sk-VERY-SECRET", failed.stdout + failed.stderr)

    def test_missing_or_malformed_secret_is_refused_by_key(self) -> None:
        """Fails if a secret missing the database URL or the CA starts services that then fail
        obscurely, or a multi-line value injects extra variables."""
        cases = [
            ({"common": {"APP_ENV": "public_demo"}, "database_ca_pem": SECRET["database_ca_pem"]},
             "secret.common: missing DATABASE_URL"),
            ({"common": SECRET["common"]}, "database_ca_pem"),
            (dict(SECRET, voice={"X": "a\nINJECTED=1"}), "secret.voice.X: must be a single-line string"),
        ]
        for secret, message in cases:
            result = self._run(secret)
            self.assertEqual(result.returncode, 1)
            self.assertIn(message, result.stderr)


if __name__ == "__main__":
    unittest.main()
