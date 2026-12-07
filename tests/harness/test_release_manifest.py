"""deploy/release_manifest.py: a release's identity without Git (Plan 3d Task 7)."""

import importlib.util
import io
import shutil
import tempfile
import unittest
from contextlib import redirect_stderr
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
SPEC = importlib.util.spec_from_file_location("release_manifest", ROOT / "deploy" / "release_manifest.py")
assert SPEC is not None and SPEC.loader is not None
release_manifest = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(release_manifest)


def _tree(base: Path) -> Path:
    """A minimal repository holding every release input."""
    for name in ("agent/pyproject.toml", "agent/uv.lock", "agent/Dockerfile", "deploy/entrypoint.sh",
                 "deploy/download_models.py", "deploy/compose.yml", "deploy/Caddyfile"):
        (base / name).parent.mkdir(parents=True, exist_ok=True)
        (base / name).write_text(name)
    (base / "agent/src/receptionist").mkdir(parents=True)
    (base / "agent/src/receptionist/a.py").write_text("x = 1\n")
    (base / "db/migrations").mkdir(parents=True)
    (base / "db/migrations/001_a.sql").write_text("SELECT 1;")
    (base / "db/migrations/013a_b.sql").write_text("SELECT 2;")
    (base / "db/seed").mkdir(parents=True)
    (base / "db/seed/demo.json").write_text("{}")
    return base


class ReleaseManifestTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = Path(tempfile.mkdtemp())
        self.root = _tree(self.tmp)

    def tearDown(self) -> None:
        shutil.rmtree(self.tmp)

    def test_digest_is_stable_and_ignores_bytecode_caches(self) -> None:
        """Fails if the same source gives two identities (an unreviewable release), or a local
        __pycache__ changes what a release is."""
        first = release_manifest.manifest(self.root, None)
        cache = self.root / "agent/src/receptionist/__pycache__"
        cache.mkdir()
        (cache / "a.cpython-312.pyc").write_bytes(b"\0")
        self.assertEqual(release_manifest.manifest(self.root, None), first)

    def test_any_source_or_migration_change_changes_the_digest(self) -> None:
        """Fails if an edited source file or migration ships under an old release identity."""
        before = release_manifest.manifest(self.root, None)["source_digest"]
        (self.root / "db/migrations/013a_b.sql").write_text("SELECT 3;")
        after = release_manifest.manifest(self.root, None)["source_digest"]
        self.assertNotEqual(before, after)

    def test_migrations_are_the_exact_sorted_manifest(self) -> None:
        """Fails if the manifest drops lettered files or reorders them."""
        self.assertEqual(release_manifest.migration_manifest(self.root), ["001_a.sql", "013a_b.sql"])

    def test_stack_config_is_identified_separately(self) -> None:
        """Fails if a Caddy or compose change is invisible to the release record."""
        before = release_manifest.manifest(self.root, None)
        (self.root / "deploy/Caddyfile").write_text("changed")
        after = release_manifest.manifest(self.root, None)
        self.assertEqual(before["source_digest"], after["source_digest"])
        self.assertNotEqual(before["stack_config_digest"], after["stack_config_digest"])

    def test_bad_image_digest_and_missing_input_are_refused(self) -> None:
        """Fails if a tag or truncated digest is recorded as the release image, or a missing
        input yields a manifest anyway."""
        with self.assertRaisesRegex(ValueError, "image digest"):
            release_manifest.manifest(self.root, "latest")
        (self.root / "db/seed/demo.json").unlink()
        (self.root / "db/seed").rmdir()
        stderr = io.StringIO()
        with redirect_stderr(stderr):
            self.assertEqual(release_manifest.main(["--root", str(self.root)]), 1)
        self.assertIn("release input missing: db/seed", stderr.getvalue())

    def test_inputs_match_the_dockerignore_allow_list_plus_the_dockerfile(self) -> None:
        """Fails if the manifest and the image's build context disagree about what ships. The
        Dockerfile is read by Docker outside the context's allow-list, but it builds the
        image, so it is an input too."""
        allowed = [
            line[1:] for line in (ROOT / ".dockerignore").read_text().splitlines()
            if line.startswith("!")
        ]
        self.assertEqual(sorted([*allowed, "agent/Dockerfile"]), sorted(release_manifest.IMAGE_INPUTS))

    def test_dockerfile_change_changes_the_release_identity(self) -> None:
        """Fails if a Dockerfile edit (base pin, user, packages) builds a different image under
        the same source digest (Task 7 review I1)."""
        before = release_manifest.manifest(self.root, None)["source_digest"]
        (self.root / "agent/Dockerfile").write_text("FROM something-else")
        self.assertNotEqual(before, release_manifest.manifest(self.root, None)["source_digest"])


if __name__ == "__main__":
    unittest.main()
