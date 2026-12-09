"""Release cutover, immutable snapshot validation, and runtime smoke tests."""

from __future__ import annotations

from contextlib import redirect_stdout
import fcntl
from io import StringIO
import json
import os
from pathlib import Path
import plistlib
import shutil
from shlex import join
from stat import S_IMODE
import subprocess
import sys
import textwrap
from unittest.mock import patch

from assembly.bbx_cli import main as bbx_main
from assembly.build_release import build_release_snapshot, validate_release_snapshot
from assembly.container import build_runtime
from boxes.fact_ledger import FactLedger
from boxes.worktree_occ import _git
from contracts.runner_contract import TurnRequest, TurnResult
from tests.assembly import _assembly_test_base
from tests.assembly._assembly_test_base import REPO_ROOT
from tests.assembly.fixtures import git, init_repo, mcp_session
from vocab import BbxError


def _clone_or_init_v10_repo(v10_clone: Path) -> None:
    if (REPO_ROOT / ".git").exists():
        git(REPO_ROOT, "clone", "--quiet", "--no-local", str(REPO_ROOT), str(v10_clone))
        return

    shutil.copytree(
        REPO_ROOT, v10_clone, symlinks=True,
        ignore=shutil.ignore_patterns("__pycache__", "*.pyc", ".DS_Store"),
    )
    git(v10_clone, "init", "-b", "main")
    git(v10_clone, "config", "user.name", "Rel")
    git(v10_clone, "config", "user.email", "rel@example.com")
    git(v10_clone, "add", "-A")
    git(v10_clone, "commit", "-m", "chore: snapshot")


class AssemblySmokeTests(_assembly_test_base.AssemblyTestBase):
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

    def test_exported_mcp_calls_work_and_cow_exec(self) -> None:
        self._use_local_snapshot()
        runtime = self.snap_a / "bbx-runtime"
        entry = self.plugins_dir / "bbx-runtime" / "bin" / "bbx-mcp"
        config = json.loads((runtime / "mcp_config.json").read_text(encoding="utf-8"))
        self.assertEqual(config["mcpServers"]["bbx"], {
            "command": "python3", "args": ["-B", "-u", "${PLUGIN_ROOT}/bin/bbx-mcp"],
            "cwd": "${PLUGIN_ROOT}", "timeoutSeconds": 960,
        })
        self.assertEqual(S_IMODE(entry.stat().st_mode), 0o555)
        self.assertTrue((runtime / "assembly" / "bbx_mcp.py").is_file())
        repo = self.tmp / "mcp repo"
        init_sha = init_repo(repo)
        env = self._env()
        env.pop("BBX_RUNTIME_BIN", None)
        with mcp_session(entry, env) as session:
            slices = [
                {"slice_id": "one", "intent": "-SLICE_TARGET=one.txt 'quoted'\n" + "中" * 23_000,
                 "scope": {"allowed": ["one.txt"]}},
                {"slice_id": "two", "intent": "SLICE_TARGET=two.txt", "scope": {"allowed": ["two.txt"]}},
            ]
            session.call("bbx_work", repo=str(repo), branch="feat/mcp", slices=slices,
                         verify_cmd="test -s one.txt || test -s two.txt", protect=["README.md"])
            result = session.receive(timeout=40)["result"]
            receipt = json.loads(result["content"][0]["text"])
            self.assertFalse(result["isError"], receipt.get("failed_slices") or receipt.get("error"))
            self.assertEqual(receipt["changed_files"], ["one.txt", "two.txt"])
            _, status = self._run_bbx("status", str(repo), receipt["run_id"])
            self.assertEqual([item["spec"]["scope"]["protected"] for item in status["run"]["slices"].values()],
                             [["README.md"], ["README.md"]])
            session.call("bbx_exec", 2, repo=str(repo), sandbox="cow",
                         prompt_text="-COW_MUTATE_PROBE 'quoted'\n" + "中" * 23_000)
            result = session.receive(timeout=40)["result"]
            receipt = json.loads(result["content"][0]["text"])
            self.assertFalse(result["isError"], receipt)
            self.assertEqual(receipt["raw_text"], "COW_OK")
            self.assertEqual(receipt["repo_head_sha"], init_sha)
            self.assertFalse((repo / "cow_probe.txt").exists())
            session.call("bbx_review", 3, repo=str(repo), branch="feat/mcp", gate="true", focus="Inspect batch")
            result = session.receive(timeout=40)["result"]
            self.assertTrue(result["isError"])
            review = json.loads(result["content"][0]["text"])
            self.assertEqual(review.get("reason"), "receipt_invalid", review)
            session.call("bbx_merge_main", 4, repo=str(repo), branch="feat/mcp", verified_sha="f" * 40)
            result = session.receive()["result"]
            self.assertTrue(result["isError"])
            self.assertNotEqual(json.loads(result["content"][0]["text"])["exit_code"], 0)

        validate_release_snapshot(self.snap_a)
        self.assertFalse(os.path.lexists(self.snap_a / "bbx-steward"))
        runtime.chmod(0o755)
        (runtime / "mcp_config.json").unlink()
        runtime.chmod(0o555)
        for allow_legacy_rollback in (False, True):
            with self.subTest(allow_legacy_rollback=allow_legacy_rollback):
                with self.assertRaisesRegex(ValueError, "mcp_config.json"):
                    validate_release_snapshot(self.snap_a, allow_legacy_rollback=allow_legacy_rollback)

    def test_release_build_rejects_retired_posthoc_sources(self) -> None:
        self._use_local_snapshot()
        source = self.tmp / "legacy-source"
        for relative in (
            "boxes/posthoc_steward", "boxes/arch_atlas", "contracts/atlas_contract.py", "assembly/steward_cli.py",
        ):
            with self.subTest(relative=relative):
                retired = source / relative
                retired.parent.mkdir(parents=True, exist_ok=True)
                retired.symlink_to("missing")
                with self.assertRaises(BbxError) as raised:
                    build_release_snapshot(source, self.releases_dir, "b" * 40)
                self.assertEqual((raised.exception.phase, raised.exception.code), ("release", "LEGACY_POSTHOC_SOURCE"))
                self.assertIn(relative, raised.exception.message)
                retired.unlink()

        sha = init_repo(source, {"assembly/bbx_cli.py": "", "contracts/atlas_contract.py": ""})
        with self.assertRaises(BbxError) as raised:
            build_release_snapshot(source, self.releases_dir, sha, from_git=True)
        self.assertEqual(raised.exception.code, "LEGACY_POSTHOC_SOURCE")
        self.assertIn("contracts/atlas_contract.py", raised.exception.message)
        self.assertFalse((self.releases_dir / sha).exists())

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
        target = build_release_snapshot(REPO_ROOT, self.releases_dir, "b" * 40)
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
        early = build_release_snapshot(REPO_ROOT, self.releases_dir, "b" * 40)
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

    def test_snapshot_exec_multi_agent_and_loop_breaker(self) -> None:
        repo = self.tmp / "exec"
        init_repo(repo)
        prompt = self.tmp / "prompt"
        prompt.write_text("Read the repository.", encoding="utf-8")
        for sandbox in ("readonly", "cow"):
            with self.subTest(sandbox=sandbox):
                code, result = self._run_bbx("exec", str(repo), "--prompt", str(prompt), "--sandbox", sandbox, "--multi-agent")
                self.assertEqual(code, 0, result)
                self.assertEqual(result["metrics"]["subagent_spawns"], 1)
                self.assertEqual(result["metrics"]["last_tool_kind"], "collabAgentToolCall")
        prompt.write_text("REPEATED_FAILURES", encoding="utf-8")
        code, result = self._run_bbx("exec", str(repo), "--prompt", str(prompt))
        self.assertEqual((code, result["reason"]), (1, "turn_loop_breaker"))
        rows, _ = FactLedger(self.log_dir).read_outbound_allowlist_batch()
        event = next(row for row in rows if row["event_id"] == result["preflight_event_id"])
        self.assertEqual(event["anomaly_type"], "TURN_LOOP_BREAKER")
        self.assertEqual(event["metrics"]["step_count"], 4)

    def test_exec_receipt_anchors_the_checkout_and_writes_output_safely(self) -> None:
        repo = self.tmp / "audit"
        main_sha = init_repo(repo)
        child = self.tmp / "audit-child"
        git(repo, "worktree", "add", "-b", "feat/audit", str(child))
        git(child, "commit", "--allow-empty", "-m", "feat: audit target")
        expected = git(child, "rev-parse", "HEAD").stdout.strip()
        self.assertNotEqual(expected, main_sha)
        out = self.tmp / "reports" / "audit.txt"
        for sandbox in ("readonly", "cow"):
            with self.subTest(sandbox=sandbox):
                code, receipt = self._run_bbx(
                    "exec", str(child), "--prompt-text", "Review", "--sandbox", sandbox, "--out", str(out),
                )
                self.assertEqual(code, 0, receipt)
                self.assertEqual(receipt["repo_head_sha"], expected)
                self.assertEqual(receipt["out"], str(out))
                self.assertTrue(out.is_file())
                self.assertEqual(out.read_text(encoding="utf-8"), receipt["raw_text"] or receipt["summary"])
                self.assertEqual(list(out.parent.iterdir()), [out])

        target = self.tmp / "untouched.txt"
        target.write_text("original", encoding="utf-8")
        out.unlink()
        out.symlink_to(target)
        code, receipt = self._run_bbx("exec", str(child), "--prompt-text", "Review", "--out", str(out))
        self.assertEqual((code, receipt["code"]), (1, "OUTPUT_WRITE_FAILED"), receipt)
        self.assertTrue(out.is_symlink())
        self.assertEqual(target.read_text(encoding="utf-8"), "original")

    def test_exec_receipt_flags_readonly_head_drift_and_keeps_cow_pinned(self) -> None:
        repo = self.tmp / "drift"
        init_repo(repo)
        rt = build_runtime(config_dir=self.cfg_dir, log_dir=self.log_dir)

        def advance_during_turn(request: TurnRequest) -> TurnResult:
            git(repo, "commit", "--allow-empty", "-m", "Concurrent change")
            return TurnResult(True, 0, raw_text=_git.head(Path(request.cwd)))

        for sandbox in ("readonly", "cow"):
            with self.subTest(sandbox=sandbox):
                before = _git.head(repo)
                with patch.object(rt.runner, "run_turn", side_effect=advance_during_turn):
                    with redirect_stdout(StringIO()) as stdout:
                        code = bbx_main(["exec", str(repo), "--prompt-text", "Review", "--sandbox", sandbox],
                                        container=rt)
                receipt = json.loads(stdout.getvalue())
                self.assertEqual(code, 0, receipt)
                after = _git.head(repo)
                self.assertNotEqual(after, before)
                if sandbox == "readonly":
                    self.assertEqual(receipt["raw_text"], after)
                    self.assertIsNone(receipt["repo_head_sha"])
                    self.assertIs(receipt["head_drifted"], True)
                else:
                    self.assertEqual(receipt["raw_text"], before)
                    self.assertEqual(receipt["repo_head_sha"], before)
                    self.assertFalse(receipt.get("head_drifted"))

    def test_4_publish_release_single_pointer_swap_and_v10_rollback(self) -> None:
        env_root = self.tmp / "cutover"
        rel_dir = env_root / "releases"
        plug_dir = env_root / "plugins"
        cfg_dir = env_root / "cfg"
        la_dir = env_root / "LaunchAgents"
        for d in (rel_dir, plug_dir, cfg_dir, la_dir):
            d.mkdir(parents=True, exist_ok=True)

        # Use two distinct V10 commits so --from-git extracts exact Git trees.
        v10_clone = self.tmp / "v10-repo-clone"
        _clone_or_init_v10_repo(v10_clone)
        # Overlay current working tree changes into commit 1 and commit 2
        for layer in ("vocab", "contracts", "boxes", "assembly", "scripts"):
            subprocess.run(["rm", "-rf", str(v10_clone / layer)], check=True)
            subprocess.run(["cp", "-R", str(REPO_ROOT / layer), str(v10_clone / layer)], check=True)
        subprocess.run(["git", "-C", str(v10_clone), "config", "user.name", "Rel"], check=True)
        subprocess.run(["git", "-C", str(v10_clone), "config", "user.email", "rel@example.com"], check=True)
        subprocess.run(["git", "-C", str(v10_clone), "add", "-A"], check=True)
        subprocess.run(["git", "-C", str(v10_clone), "commit", "--allow-empty", "-m", "chore: v10 release 1"], check=True, capture_output=True)
        sha_1 = subprocess.check_output(["git", "-C", str(v10_clone), "rev-parse", "HEAD"], text=True).strip()
        (v10_clone / "README.md").write_text("# V10 Release 2\n", encoding="utf-8")
        subprocess.run(["git", "-C", str(v10_clone), "add", "README.md"], check=True)
        subprocess.run(["git", "-C", str(v10_clone), "commit", "-m", "chore: v10 release 2"], check=True, capture_output=True)
        sha_2 = subprocess.check_output(["git", "-C", str(v10_clone), "rev-parse", "HEAD"], text=True).strip()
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

    def test_5_astra_review_regressions_1_to_14(self) -> None:
        import time
        import tomllib

        self._use_local_snapshot()

        # ISSUE-2 & ISSUE-12: Malformed non-string identity field fails closed; normal abstain tool returns 'allow'
        _, bad_id_out = self._run_hook(
            "PreToolUse",
            json.dumps({
                "cwd": str(self.tmp),
                "lastUserInput": {"unexpected": "dict"},
                "toolCall": {"name": "read_file", "args": {"path": str(self.tmp / "x.txt")}},
            }),
        )
        self.assertEqual(json.loads(bad_id_out)["decision"], "deny")
        self.assertIn("HOOK_FAIL_CLOSED", json.loads(bad_id_out)["reason"])

        _, abstain_out = self._run_hook(
            "PreToolUse",
            json.dumps({
                "cwd": str(self.tmp),
                "lastUserInput": "Hello coordinator",
                "toolCall": {"name": "ask_question", "args": {"questions": []}},
            }),
        )
        self.assertEqual(json.loads(abstain_out)["decision"], "allow")

        # ISSUE-1: Trigger warm pool via bbx exec and verify generated codex-home/config.toml denies ~/.ssh & ~/.aws!
        repo = self.tmp / "reg-repo"
        init_repo(repo)
        prompt_md = self.tmp / "p.md"
        prompt_md.write_text("Check config", encoding="utf-8")
        c_exec, _ = self._run_bbx("exec", str(repo), "--sandbox", "readonly", "--prompt", str(prompt_md))
        self.assertEqual(c_exec, 0)
        cfg_toml = tomllib.loads((self.cfg_dir / "codex-home" / "config.toml").read_text(encoding="utf-8"))
        self.assertEqual(cfg_toml["default_permissions"], "bbx_readonly")
        self.assertIn("bbx_readonly", cfg_toml["permissions"])
        self.assertNotIn("bbx_workspace", cfg_toml["permissions"])
        fs_map = cfg_toml["permissions"]["bbx_readonly"]["filesystem"]
        self.assertEqual(fs_map.get(str(self.home / ".ssh")), "none")
        self.assertEqual(fs_map.get(str(self.home / ".aws")), "none")
        self.assertEqual(fs_map.get(str(self.home / ".codex" / "auth.json")), "none")
        self.assertEqual(fs_map.get(str(self.home / ".codex" / "config.toml")), "none")
        self.assertNotIn(str(self.home / ".codex"), fs_map)

        # ISSUE-4: Idempotent build_release_snapshot preserves existing directory & file inodes without unfreezing!
        bin_inode_before = (self.snap_a / "bbx-runtime/bin/bbx").stat().st_ino
        rebuilt = build_release_snapshot(REPO_ROOT, self.releases_dir, self.sha_a)
        self.assertEqual(rebuilt, self.snap_a)
        self.assertEqual((self.snap_a / "bbx-runtime/bin/bbx").stat().st_ino, bin_inode_before)

        # ISSUE-13: ro_query sorts newer run z-new ahead of older run a-old using mtime_ns fallback!
        for rid in ("a-old", "z-new"):
            time.sleep(0.02)
            rc, _ = self._run_bbx(
                "work",
                str(repo),
                "--branch",
                f"feat/{rid}",
                "--goal",
                rid,
                "--run-id",
                rid,
                "--slices",
                json.dumps([{"slice_id": "s1", "spec": {"intent": "x", "scope": {"allowed": ["a/**"]}, "verify_cmd": "true"}}]),
                "--max-attempts", "1",
            )
            self.assertEqual(rc, 1)
        ro_script = self.snap_a / "bbx-observer/sidecars/bbx_observer/ro_query.py"
        ro_out = subprocess.check_output([sys.executable, "-B", str(ro_script), "--repo", str(repo)], env=self._env(), text=True)
        run_ids = [row["run_id"] for row in json.loads(ro_out)["runs"]]
        self.assertEqual(run_ids[:2], ["z-new", "a-old"])

        # ISSUE-10 & ISSUE-11:
        # (a) When worker succeeds (SLICE_TARGET) and verify_cmd fails ('false'), PostToolUse is NOT deduplicated away!
        occ = build_runtime(config_dir=self.cfg_dir, log_dir=self.log_dir).occ
        occ.batch_init(
            repo, branch="feat/vfail", goal="vfail", run_id="vfail-run",
            slices=[{"slice_id": "s1", "intent": "SLICE_TARGET=a/f.py",
                     "scope": {"allowed": ["a/**"]}, "verify_cmd": "false"}],
        )
        rc_run, res_run = self._run_bbx("run", str(repo), "vfail-run", "s1", "--auto-stage")
        self.assertNotEqual(rc_run, 0)
        self.assertFalse(res_run["ok"])
        self.assertNotIn("preflight_event_id", res_run)

        # (b) Proxy failure on bbx run DOES carry preflight_event_id and deduplicates in PostToolUse!
        rc_pfail, res_pfail = self._run_bbx(
            "run",
            str(repo),
            "z-new",
            "s1",
            extra_env={"BBX_PROXY_HOST": "not-an-ip"},
        )
        self.assertNotEqual(rc_pfail, 0)
        self.assertTrue(res_pfail.get("preflight_event_id"))

        # ISSUE-3, 6, 7, 8, 9: Non-V10 commit rejected; relative --releases-dir works; smoke failure rolls back pointers!
        v10_clone = self.tmp / "v10-cut2"
        _clone_or_init_v10_repo(v10_clone)
        for layer in ("vocab", "contracts", "boxes", "assembly", "scripts"):
            subprocess.run(["rm", "-rf", str(v10_clone / layer)], check=True)
            subprocess.run(["cp", "-R", str(REPO_ROOT / layer), str(v10_clone / layer)], check=True)
        subprocess.run(["git", "-C", str(v10_clone), "config", "user.name", "Rel"], check=True)
        subprocess.run(["git", "-C", str(v10_clone), "config", "user.email", "rel@example.com"], check=True)
        subprocess.run(["git", "-C", str(v10_clone), "add", "-A"], check=True)
        subprocess.run(["git", "-C", str(v10_clone), "commit", "--allow-empty", "-m", "chore: rel"], check=True, capture_output=True)
        head_sha = subprocess.check_output(["git", "-C", str(v10_clone), "rev-parse", "HEAD"], text=True).strip()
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
        subprocess.run(["git", "-C", str(v10_clone), "add", "README.md"], check=True)
        subprocess.run(["git", "-C", str(v10_clone), "commit", "-m", "chore: rel2"], check=True, capture_output=True)
        sha_fail = subprocess.check_output(["git", "-C", str(v10_clone), "rev-parse", "HEAD"], text=True).strip()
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
