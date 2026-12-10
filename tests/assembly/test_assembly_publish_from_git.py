"""Publication and rollback of snapshots exported from pinned Git commits."""

from __future__ import annotations

import fcntl
import json
import os
from pathlib import Path
import plistlib
import shutil
import subprocess
from tempfile import TemporaryDirectory

from assembly.build_release import validate_release_snapshot
from tests.assembly import _assembly_test_base
from tests.assembly._assembly_test_base import REPO_ROOT
from tests.assembly.fixtures import commit, init_repo


class AssemblyPublishFromGitTests(_assembly_test_base.RuntimeTestBase):
    @classmethod
    def setUpClass(cls) -> None:
        super().setUpClass()
        scratch = TemporaryDirectory(prefix="bbx-release-git-")
        cls.addClassCleanup(scratch.cleanup)
        cls.release_repo = Path(scratch.name) / "repo"
        # Seed two pinned commits with only the source trees used by the publisher.
        for layer in ("vocab", "contracts", "boxes", "assembly", "scripts"):
            shutil.copytree(REPO_ROOT / layer, cls.release_repo / layer, symlinks=True,
                            ignore=shutil.ignore_patterns("__pycache__", "*.pyc", ".DS_Store"))
        cls.first_release = init_repo(cls.release_repo)
        (cls.release_repo / "README.md").write_text("# V10 Release 2\n", encoding="utf-8")
        cls.second_release = commit(cls.release_repo, "-am", "chore: v10 release 2")

    def setUp(self) -> None:
        super().setUp()
        self.publish_root = self.tmp / "publish"
        self.publish_plugins = self.publish_root / "plugins"
        self.publish_cfg = self.publish_root / "cfg"
        self.publish_launchagents = self.publish_root / "LaunchAgents"
        for path in (self.publish_plugins, self.publish_cfg, self.publish_launchagents):
            path.mkdir(parents=True)

    def _run_publisher(
        self, releases: str | Path, *args: str, extra_env: dict[str, str] | None = None, check: bool = True,
    ) -> subprocess.CompletedProcess[str]:
        return subprocess.run(
            [
                "bash", str(self.release_repo / "scripts/publish-release.sh"),
                "--releases-dir", str(releases),
                "--plugins-dir", str(self.publish_plugins),
                "--config-dir", str(self.publish_cfg),
                "--launchagents-dir", str(self.publish_launchagents),
                "--skip-launchctl", *args,
            ],
            cwd=self.publish_root,
            env=self._env(extra_env),
            capture_output=True,
            text=True,
            timeout=60,
            check=check,
        )

    def test_publish_release_single_pointer_swap_and_v10_rollback(self) -> None:
        rel_dir = self.publish_root / "releases"
        # Use two distinct V10 commits so --from-git extracts exact Git trees.
        sha_1, sha_2 = self.first_release, self.second_release
        steward_label = "com.bbx.posthoc-steward"
        steward_plist = self.publish_launchagents / f"{steward_label}.plist"
        legacy_snapshot = rel_dir / sha_1
        legacy_steward = legacy_snapshot / "bbx-steward/bin/bbx-steward"

        for sha in (sha_1, sha_2):
            res = self._run_publisher(rel_dir, "--target-sha", sha)
            self.assertTrue(json.loads(res.stdout.strip().splitlines()[-1])["ok"])
            self.assertEqual(
                {bundle.name for bundle in (rel_dir / sha).iterdir()},
                {"bbx-runtime", "bbx-conductor", "bbx-observer"},
            )
            if sha == sha_1:
                legacy_snapshot.chmod(0o755)
                legacy_steward.parent.mkdir(parents=True)
                legacy_steward.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
                for path in (legacy_steward, *legacy_steward.parents[:3]):
                    path.chmod(0o555)
                steward_plist.write_bytes(plistlib.dumps({
                    "Label": steward_label, "ProgramArguments": [str(legacy_steward)],
                }))

        self.assertEqual(os.readlink(rel_dir / "current"), str(rel_dir / sha_2))
        self.assertFalse(steward_plist.exists())
        for b in ("bbx-runtime", "bbx-conductor"):
            self.assertEqual(os.readlink(self.publish_plugins / b), str(rel_dir / "current" / b))
        self.assertFalse((self.publish_plugins / "bbx-observer").exists())
        self.assertTrue((rel_dir / "current" / "bbx-observer").is_dir())

        # Verify .pool-launch.lock was released before/after smoke check!
        lock_fd = os.open(self.publish_cfg / ".pool-launch.lock", os.O_RDWR)
        try:
            fcntl.flock(lock_fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            fcntl.flock(lock_fd, fcntl.LOCK_UN)
        finally:
            os.close(lock_fd)

        with self.assertRaisesRegex(ValueError, "bbx-steward"):
            validate_release_snapshot(legacy_snapshot)
        validate_release_snapshot(legacy_snapshot, allow_legacy_rollback=True)
        self._run_publisher(rel_dir, "--rollback", sha_1)
        self.assertEqual(os.readlink(rel_dir / "current"), str(rel_dir / sha_1))
        self.assertTrue((rel_dir / "current/bbx-steward/bin/bbx-steward").is_file())

    def test_publish_with_relative_release_dir_rolls_back_on_failed_smoke(self) -> None:
        head_sha = self.first_release

        # Non-existent commit SHA rejected (--from-git)!
        bad_pub = self._run_publisher(self.tmp / "r2", "--target-sha", "f" * 40, check=False)
        self.assertNotEqual(bad_pub.returncode, 0)

        # Relative --releases-dir publishes the three-bundle snapshot.
        self._run_publisher("./releases-rel", "--target-sha", head_sha)
        rel_dir = self.publish_root / "releases-rel"
        self.assertTrue((self.publish_plugins / "bbx-runtime/bin/bbx").is_file())
        self.assertFalse((self.publish_plugins / "bbx-steward").exists())
        self.assertFalse(os.path.lexists(rel_dir / "current/bbx-steward"))

        # Failing post-swap smoke check rolls back pointer to previous state!
        bad_smoke_parent = self.publish_root / "not-a-dir-file"
        bad_smoke_parent.write_text("block mkdir", encoding="utf-8")
        fail_smoke = self._run_publisher(
            rel_dir, "--target-sha", self.second_release,
            extra_env={"BBX_SMOKE_TMPDIR": str(bad_smoke_parent)}, check=False,
        )
        self.assertNotEqual(fail_smoke.returncode, 0)
        self.assertEqual(os.readlink(rel_dir / "current"), str((rel_dir / head_sha).resolve()))
