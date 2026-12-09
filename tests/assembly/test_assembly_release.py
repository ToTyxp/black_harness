"""Release snapshot validation, rollback, and headless operation."""

from __future__ import annotations

import json
import os
from pathlib import Path
import plistlib
from shlex import join
import subprocess
import textwrap

from assembly.build_release import build_release_snapshot, validate_release_snapshot
from assembly.container import build_runtime
from tests.assembly import _assembly_test_base
from tests.assembly._assembly_test_base import REPO_ROOT
from tests.assembly.fixtures import init_repo
from vocab import BbxError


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

    def test_release_build_is_idempotent(self) -> None:
        self._use_local_snapshot()
        # Reusing an existing snapshot preserves its files and permissions.
        bin_inode_before = (self.snap_a / "bbx-runtime/bin/bbx").stat().st_ino
        rebuilt = build_release_snapshot(REPO_ROOT, self.releases_dir, self.sha_a)
        self.assertEqual(rebuilt, self.snap_a)
        self.assertEqual((self.snap_a / "bbx-runtime/bin/bbx").stat().st_ino, bin_inode_before)

    def test_1_headless_parallel_occ_hooks_and_merge_without_conductor(self) -> None:
        self.assertFalse((self.plugins_dir / "bbx-conductor").exists())
        repo = self.tmp / "biz-repo"
        init_sha = self.init_repo(repo)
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
        rt = build_runtime(config_dir=self.cfg_dir, log_dir=self.log_dir)
        occ = rt.occ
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
                payload = json.dumps({
                    "cwd": str(cwd), "workspace": str(repo), "lastUserInput": lock_msg,
                    "toolCall": {"name": tool, "args": args},
                })
                if tool == "run_command" and args["commandLine"] == "git merge main":
                    hook_code, out = self._run_hook("PreToolUse", payload)
                else:
                    hook_code, out = self._local_hook(rt, "PreToolUse", payload)
                self.assertEqual(hook_code, 0, out)
                decision = json.loads(out)
                self.assertEqual(decision["decision"], expected, decision)

        code, merged = self._run_bbx("merge-main", str(repo), branch, verified_sha, "--cleanup")
        self.assertEqual(code, 0, merged)
        self.assertTrue((repo / "mod_a/hello.py").is_file())
        self.assertTrue((repo / "mod_b/world.py").is_file())
