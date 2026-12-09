"""Publication, rollback, and headless operation from immutable snapshots."""

from __future__ import annotations

import fcntl
import json
import os
from pathlib import Path
import plistlib
from shlex import join
import shutil
import subprocess
import textwrap

from assembly.build_release import build_release_snapshot, validate_release_snapshot
from assembly.container import build_runtime
from tests.assembly import _assembly_test_base
from tests.assembly._assembly_test_base import REPO_ROOT
from tests.assembly.fixtures import git, init_repo
from vocab import BbxError


def _init_v10_release_repo(path: Path) -> str:
    # The publisher archives pinned commits. Seed only the source trees it needs.
    for layer in ("vocab", "contracts", "boxes", "assembly", "scripts"):
        shutil.copytree(REPO_ROOT / layer, path / layer, symlinks=True,
                        ignore=shutil.ignore_patterns("__pycache__", "*.pyc", ".DS_Store"))
    return init_repo(path)


class AssemblyReleaseTests(_assembly_test_base.AssemblyTestBase):
    def _run_publisher(self, *args: str, extra_env: dict[str, str] | None = None) -> subprocess.CompletedProcess[str]:
        return subprocess.run(
            [
                "bash", str(REPO_ROOT / "scripts/publish-release.sh"),
                "--releases-dir", str(self.releases_dir),
                "--plugins-dir", str(self.plugins_dir),
                "--config-dir", str(self.cfg_dir),
                "--launchagents-dir", str(self.launch_dir),
                *args,
            ],
            env=self._env(extra_env),
            capture_output=True,
            text=True,
            timeout=60,
        )

    def test_release_build_rejects_retired_posthoc_sources(self) -> None:
        releases = self.tmp / "rejected-releases"
        source = self.tmp / "legacy-source"
        for relative in (
            "boxes/posthoc_steward", "boxes/arch_atlas", "contracts/atlas_contract.py", "assembly/steward_cli.py",
        ):
            with self.subTest(relative=relative):
                retired = source / relative
                retired.parent.mkdir(parents=True, exist_ok=True)
                retired.symlink_to("missing")
                with self.assertRaises(BbxError) as raised:
                    build_release_snapshot(source, releases, "b" * 40)
                self.assertEqual((raised.exception.phase, raised.exception.code), ("release", "LEGACY_POSTHOC_SOURCE"))
                self.assertIn(relative, raised.exception.message)
                retired.unlink()

        sha = init_repo(source, {"assembly/bbx_cli.py": "", "contracts/atlas_contract.py": ""})
        with self.assertRaises(BbxError) as raised:
            build_release_snapshot(source, releases, sha, from_git=True)
        self.assertEqual(raised.exception.code, "LEGACY_POSTHOC_SOURCE")
        self.assertIn("contracts/atlas_contract.py", raised.exception.message)
        self.assertFalse((releases / sha).exists())

    def test_release_validation_rejects_retired_contract_in_three_bundle_snapshot(self) -> None:
        self._use_local_snapshot()
        relative = "bbx-runtime/contracts/atlas_contract.py"
        retired = self.snap_a / relative
        retired.parent.chmod(0o755)
        retired.touch()
        retired.chmod(0o444)
        retired.parent.chmod(0o555)
        with self.assertRaises(ValueError) as raised:
            validate_release_snapshot(self.snap_a)
        self.assertIn(relative, str(raised.exception))

    def test_publish_retries_when_launchctl_confirms_steward_is_unloaded(self) -> None:
        self._use_local_snapshot()
        target = self._copy_shared_snapshot("b" * 40)
        current = self.releases_dir / "current"
        runtime = self.plugins_dir / "bbx-runtime"
        runtime.unlink()
        runtime.symlink_to(self.snap_a / "bbx-runtime")
        (self.plugins_dir / "bbx-observer").symlink_to(self.snap_a / "bbx-observer")
        previous_plugins = {link.name: os.readlink(link) for link in self.plugins_dir.iterdir()}

        label = "com.bbx.posthoc-steward"
        plist = self.launch_dir / f"{label}.plist"
        plist_bytes = plistlib.dumps({"Label": label})
        plist.write_bytes(plist_bytes)
        launchctl = self.tmp / "launchctl"
        launchctl.write_text(textwrap.dedent(f"""\
            #!/bin/sh
            case "$1" in
                bootout)
                    echo 'Boot-out failed: 5: Input/output error' >&2
                    exit 5 ;;
                print)
                    [ "$2" = 'gui/{os.getuid()}/{label}' ] || exit 1
                    if [ "$BBX_TEST_STEWARD_LOADED" = 1 ]; then
                        echo 'state = running'
                        echo 'BBX_STEWARD_STATE_DIR => /tmp/no such process'
                        exit 0
                    fi
                    echo 'Could not find service' >&2
                    exit 113 ;;
                bootstrap) exit 0 ;;
                *) exit 1 ;;
            esac
        """), encoding="utf-8")
        launchctl.chmod(0o755)
        env = {"PATH": os.pathsep.join((str(launchctl.parent), os.environ.get("PATH", os.defpath)))}

        failed = self._run_publisher("--target-sha", target.name, extra_env={**env, "BBX_TEST_STEWARD_LOADED": "1"})
        self.assertEqual(failed.returncode, 1, failed.stderr)
        self.assertIn("Release cutover failed (rolled back)", failed.stderr)
        self.assertIn("bootout=5, print=0", failed.stderr)
        self.assertEqual(os.readlink(current), str(self.snap_a))
        self.assertEqual({link.name: os.readlink(link) for link in self.plugins_dir.iterdir()}, previous_plugins)
        self.assertEqual(plist.read_bytes(), plist_bytes)

        published = self._run_publisher("--target-sha", target.name, extra_env={**env, "BBX_TEST_STEWARD_LOADED": "0"})
        self.assertEqual(published.returncode, 0, published.stderr)
        self.assertTrue(json.loads(published.stdout)["ok"])
        self.assertEqual(os.readlink(current), str(target))
        self.assertFalse(os.path.lexists(plist))

    def test_publish_rolls_back_to_three_bundle_snapshot_before_mcp(self) -> None:
        self._use_local_snapshot()
        early = self._copy_shared_snapshot("b" * 40)
        runtime = early / "bbx-runtime"
        runtime.chmod(0o755)
        (runtime / "mcp_config.json").unlink()
        runtime.chmod(0o555)

        current = self.releases_dir / "current"
        rollback_args = ("--rollback", early.name, "--skip-launchctl")
        partial = self._run_publisher(*rollback_args)
        self.assertEqual(partial.returncode, 1, partial.stderr)
        self.assertIn("Release preparation failed: Missing release file: bbx-runtime/mcp_config.json", partial.stderr)
        self.assertEqual(os.readlink(current), str(self.snap_a))

        for entry in (runtime / "bin/bbx-mcp", runtime / "assembly/bbx_mcp.py"):
            entry.parent.chmod(0o755)
            entry.unlink()
            entry.parent.chmod(0o555)
        with self.assertRaisesRegex(ValueError, "mcp_config.json"):
            validate_release_snapshot(early)

        rolled_back = self._run_publisher(*rollback_args)
        self.assertEqual(rolled_back.returncode, 0, rolled_back.stderr)
        self.assertEqual(json.loads(rolled_back.stdout)["mode"], "rollback_v10")
        self.assertEqual(os.readlink(current), str(early))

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
        sha_1 = _init_v10_release_repo(v10_clone)
        (v10_clone / "README.md").write_text("# V10 Release 2\n", encoding="utf-8")
        git(v10_clone, "add", "README.md")
        git(v10_clone, "commit", "-m", "chore: v10 release 2")
        sha_2 = git(v10_clone, "rev-parse", "HEAD").stdout.strip()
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

    def test_release_build_is_idempotent(self) -> None:
        self._use_local_snapshot()
        # Reusing an existing snapshot preserves its files and permissions.
        bin_inode_before = (self.snap_a / "bbx-runtime/bin/bbx").stat().st_ino
        rebuilt = build_release_snapshot(REPO_ROOT, self.releases_dir, self.sha_a)
        self.assertEqual(rebuilt, self.snap_a)
        self.assertEqual((self.snap_a / "bbx-runtime/bin/bbx").stat().st_ino, bin_inode_before)

    def test_publish_with_relative_release_dir_rolls_back_on_failed_smoke(self) -> None:
        v10_clone = self.tmp / "v10-cut2"
        head_sha = _init_v10_release_repo(v10_clone)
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
        (v10_clone / "README.md").write_text("# Next\n", encoding="utf-8")
        git(v10_clone, "add", "README.md")
        git(v10_clone, "commit", "-m", "chore: rel2")
        sha_fail = git(v10_clone, "rev-parse", "HEAD").stdout.strip()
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

    def test_1_headless_parallel_occ_hooks_and_merge_without_conductor(self) -> None:
        self.assertFalse((self.plugins_dir / "bbx-conductor").exists())
        repo = self.tmp / "biz-repo"
        init_sha = init_repo(repo)
        barrier_dir = self.tmp / "barrier"
        barrier_dir.mkdir()

        slices = [
            {
                "slice_id": "s1-mod-a",
                "spec": {
                    "intent": f"SLICE_TARGET=mod_a/hello.py BARRIER={barrier_dir}",
                    "scope": {"allowed": ["mod_a/**"], "protected": ["local-a.md", "README.md"]},
                    "verify_cmd": "test -f mod_a/hello.py",
                },
            },
            {
                "slice_id": "s2-mod-b",
                "spec": {
                    "intent": f"SLICE_TARGET=mod_b/world.py BARRIER={barrier_dir}",
                    "scope": {"allowed": ["mod_b/**"], "protected": ["local-b.md"]},
                    "verify_cmd": "test -f mod_b/world.py",
                },
            },
        ]
        slices[1].update(slices[1].pop("spec"))
        slices[1]["intent"] += " " + "中" * 25_000
        branch = "feat/parallel-smoke"
        code, work = self._run_bbx(
            "work", str(repo), "--branch", branch,
            "--slices", "-", "--protect", '["README.md", "README.md"]', "--head-start-sec", "0",
            stdin=json.dumps(slices, ensure_ascii=False),
        )
        self.assertEqual(code, 0, work.get("failed_slices") or work.get("error"))
        run_id = work["run_id"]
        self.assertTrue(all(result["staged"] for result in work["results"]))
        self.assertEqual(len(list(barrier_dir.glob("entered-*"))), 2)
        verified_sha = work["head_sha"]
        _, init_res = self._run_bbx("status", str(repo), run_id)
        self.assertNotEqual(verified_sha, init_sha)

        self.assertEqual(
            [item["spec"]["scope"]["protected"] for item in init_res["run"]["slices"].values()],
            [["local-a.md", "README.md"], ["local-b.md", "README.md"]],
        )
        occ = build_runtime(config_dir=self.cfg_dir, log_dir=self.log_dir).occ
        other_branch, other_run = "feat/other", "other-run"
        occ.batch_init(repo, branch=other_branch, goal="Other", run_id=other_run, slices=[{
            "slice_id": "s1-mod-a", "intent": "Other", "verify_cmd": "true",
            "scope": {"allowed": ["mod_a/**"], "protected": ["README.md"]},
        }])
        lock_msg = f"[SUBAGENT_LOCK role=squad_lead branch={branch} repo={repo} protect=README.md]"
        child = Path(work["child_wt"])
        cli = ["python3", "-B", str(self.bbx_bin)]
        work_args = {"repo": str(repo), "branch": branch, "intent": "Next wave", "verify_cmd": "true"}
        reverify_args = {"repo": str(repo), "run_id": run_id, "slice_id": "s1-mod-a"}
        for cwd, tool, args, expected in (
            (repo, "run_command", {"commandLine": join([*cli, "run", str(repo), run_id, "s1-mod-a"])}, "allow"),
            (repo, "run_command", {"commandLine": join([*cli, "reverify", str(repo), run_id, "s2-mod-b"])}, "allow"),
            (repo, "run_command", {"commandLine": join([*cli, "reverify", str(repo), other_run, "s1-mod-a"])}, "deny"),
            (repo, "run_command", {"commandLine": join([
                *cli, "work", str(repo), "--branch", branch, "--intent", "Next wave", "--verify-cmd", "true",
            ])}, "deny"),
            (repo, "run_command", {"commandLine": join([*cli, "merge-main", str(repo), branch, verified_sha])}, "deny"),
            (repo, "bbx_reverify", reverify_args, "allow"),
            (repo, "bbx_reverify", {**reverify_args, "run_id": other_run}, "deny"),
            (repo, "bbx_work", {**work_args, "protect": ["README.md"]}, "allow"),
            (repo, "bbx_work", {**work_args, "branch": other_branch, "protect": ["README.md"]}, "deny"),
            (repo, "bbx_work", work_args, "deny"),
            (repo, "bbx_merge_main", {"repo": str(repo), "branch": branch, "verified_sha": verified_sha}, "deny"),
            (child, "edit_file", {"path": str(child / "README.md")}, "deny"),
            (child, "edit_file", {"path": str(child / "mod_a/hello.py")}, "allow"),
            (child, "run_command", {"commandLine": "git merge main"}, "allow"),
            (child, "run_command", {"commandLine": "git rebase main"}, "deny"),
        ):
            with self.subTest(cwd=cwd, tool=tool, args=args):
                hook_code, out = self._run_hook("PreToolUse", json.dumps({
                    "cwd": str(cwd), "workspace": str(repo), "lastUserInput": lock_msg,
                    "toolCall": {"name": tool, "args": args},
                }))
                self.assertEqual(hook_code, 0, out)
                decision = json.loads(out)
                self.assertEqual(decision["decision"], expected, decision)

        code, merged = self._run_bbx("merge-main", str(repo), branch, verified_sha, "--cleanup")
        self.assertEqual(code, 0, merged)
        self.assertTrue((repo / "mod_a/hello.py").is_file())
        self.assertTrue((repo / "mod_b/world.py").is_file())
