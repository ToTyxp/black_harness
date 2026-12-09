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
from tests.assembly.fixtures import git, init_repo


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
        git(cls.release_repo, "commit", "-am", "chore: v10 release 2")
        cls.second_release = git(cls.release_repo, "rev-parse", "HEAD").stdout.strip()

    def test_publish_release_single_pointer_swap_and_v10_rollback(self) -> None:
        env_root = self.tmp / "cutover"
        rel_dir = env_root / "releases"
        plug_dir = env_root / "plugins"
        cfg_dir = env_root / "cfg"
        la_dir = env_root / "LaunchAgents"
        for d in (rel_dir, plug_dir, cfg_dir, la_dir):
            d.mkdir(parents=True, exist_ok=True)

        # Use two distinct V10 commits so --from-git extracts exact Git trees.
        v10_clone = self.tmp / "v10-repo-clone"
        shutil.copytree(self.release_repo, v10_clone, symlinks=True)
        sha_1, sha_2 = self.first_release, self.second_release
        pub_script = v10_clone / "scripts/publish-release.sh"
        steward_label = "com.bbx.posthoc-steward"
        steward_plist = la_dir / f"{steward_label}.plist"
        legacy_snapshot = rel_dir / sha_1
        legacy_steward = legacy_snapshot / "bbx-steward/bin/bbx-steward"

        for sha in (sha_1, sha_2):
            res = subprocess.run(
                [
                    "bash",
                    str(pub_script),
                    "--target-sha",
                    sha,
                    "--releases-dir",
                    str(rel_dir),
                    "--plugins-dir",
                    str(plug_dir),
                    "--config-dir",
                    str(cfg_dir),
                    "--launchagents-dir",
                    str(la_dir),
                    "--skip-launchctl",
                ],
                env=self._env(),
                capture_output=True,
                text=True,
                check=True,
            )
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
            self.assertEqual(os.readlink(plug_dir / b), str(rel_dir / "current" / b))
        self.assertFalse((plug_dir / "bbx-observer").exists())
        self.assertTrue((rel_dir / "current" / "bbx-observer").is_dir())

        # Verify .pool-launch.lock was released before/after smoke check!
        lock_fd = os.open(cfg_dir / ".pool-launch.lock", os.O_RDWR)
        try:
            fcntl.flock(lock_fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            fcntl.flock(lock_fd, fcntl.LOCK_UN)
        finally:
            os.close(lock_fd)

        with self.assertRaisesRegex(ValueError, "bbx-steward"):
            validate_release_snapshot(legacy_snapshot)
        validate_release_snapshot(legacy_snapshot, allow_legacy_rollback=True)
        subprocess.run(
            [
                "bash",
                str(pub_script),
                "--rollback",
                sha_1,
                "--releases-dir",
                str(rel_dir),
                "--plugins-dir",
                str(plug_dir),
                "--config-dir",
                str(cfg_dir),
                "--launchagents-dir",
                str(la_dir),
                "--skip-launchctl",
            ],
            env=self._env(),
            check=True,
            capture_output=True,
        )
        self.assertEqual(os.readlink(rel_dir / "current"), str(rel_dir / sha_1))
        self.assertTrue((rel_dir / "current/bbx-steward/bin/bbx-steward").is_file())

    def test_publish_with_relative_release_dir_rolls_back_on_failed_smoke(self) -> None:
        v10_clone = self.tmp / "v10-cut2"
        shutil.copytree(self.release_repo, v10_clone, symlinks=True)
        head_sha = self.first_release
        pub = v10_clone / "scripts/publish-release.sh"

        # Non-existent commit SHA rejected (--from-git)!
        bad_pub = subprocess.run(
            ["bash", str(pub), "--target-sha", "f" * 40, "--releases-dir", str(self.tmp / "r2"), "--skip-launchctl"],
            env=self._env(),
            capture_output=True,
            text=True,
        )
        self.assertNotEqual(bad_pub.returncode, 0)

        # Relative --releases-dir publishes the three-bundle snapshot.
        c2 = self.tmp / "reltest"
        p_dir = c2 / "plugins"
        la_dir = c2 / "la"
        for d in (p_dir, la_dir):
            d.mkdir(parents=True, exist_ok=True)
        subprocess.run(
            [
                "bash",
                str(pub),
                "--target-sha",
                head_sha,
                "--releases-dir",
                "./releases-rel",
                "--plugins-dir",
                str(p_dir),
                "--config-dir",
                str(c2 / "cfg"),
                "--launchagents-dir",
                str(la_dir),
                "--skip-launchctl",
            ],
            cwd=str(c2),
            env=self._env(),
            check=True,
            capture_output=True,
        )
        self.assertTrue((p_dir / "bbx-runtime/bin/bbx").is_file())
        self.assertFalse((p_dir / "bbx-steward").exists())
        self.assertFalse(os.path.lexists(c2 / "releases-rel/current/bbx-steward"))

        # Failing post-swap smoke check rolls back pointer to previous state!
        bad_smoke_parent = c2 / "not-a-dir-file"
        bad_smoke_parent.write_text("block mkdir", encoding="utf-8")
        sha_fail = self.second_release
        fail_smoke = subprocess.run(
            [
                "bash",
                str(pub),
                "--target-sha",
                sha_fail,
                "--releases-dir",
                str(c2 / "releases-rel"),
                "--plugins-dir",
                str(p_dir),
                "--config-dir",
                str(c2 / "cfg"),
                "--launchagents-dir",
                str(la_dir),
                "--skip-launchctl",
            ],
            env=self._env({"BBX_SMOKE_TMPDIR": str(bad_smoke_parent)}),
            capture_output=True,
            text=True,
        )
        self.assertNotEqual(fail_smoke.returncode, 0)
        self.assertEqual(os.readlink(c2 / "releases-rel/current"), str((c2 / "releases-rel" / head_sha).resolve()))
