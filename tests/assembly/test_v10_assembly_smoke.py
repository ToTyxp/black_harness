"""Tier-2 exported-snapshot assembly smoke tests for BBX V10."""

from __future__ import annotations

from contextlib import redirect_stdout
import fcntl
from io import StringIO
import json
import os
from pathlib import Path
import plistlib
from shlex import join
import shutil
from stat import S_IMODE
import subprocess
import sys
from tempfile import TemporaryDirectory
import textwrap
from threading import Barrier
import unittest
from unittest.mock import patch

from assembly.bbx_cli import main as bbx_main
from assembly.build_release import build_release_snapshot, validate_release_snapshot
from assembly.container import build_runtime
from boxes.fact_ledger import FactLedger
from boxes.worktree_occ import _git
from contracts.cli_contract import CLI_CONTRACT_VERSION
from contracts.runner_contract import TurnRequest, TurnResult
from tests.assembly.fake_codex_server import commit_file
from tests.assembly.fixtures import (
    SCORECARD_METRICS, SHARED_CONTENT, SHARED_FILE, LoopbackListener, git, init_repo, mcp_session,
)
from vocab import BbxError

REPO_ROOT = Path(__file__).resolve().parents[2]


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


class AssemblySmokeTests(unittest.TestCase):
    def setUp(self) -> None:
        # Short /tmp root so macOS UNIX domain socket path (< 104 bytes) never overflows!
        try:
            self._short_tmp = TemporaryDirectory(dir="/tmp", prefix="bbx10-")
        except PermissionError:
            self._short_tmp = TemporaryDirectory(prefix="bbx10-")
        self.tmp = Path(self._short_tmp.name).resolve()
        self.listener = LoopbackListener()

        self.fake_bin = Path(__file__).resolve().parent / "fake_codex_server.py"

        self.home = self.tmp / "home"
        self.releases_dir = self.home / ".gemini-codex-runs" / "releases"
        self.plugins_dir = self.home / ".gemini" / "config" / "plugins"
        self.sidecars_dir = self.home / ".gemini" / "config" / "sidecars"
        self.launch_dir = self.home / "Library" / "LaunchAgents"
        self.cfg_dir = self.tmp / "cfg"
        self.log_dir = self.tmp / "logs"
        for d in (self.releases_dir, self.plugins_dir, self.sidecars_dir, self.launch_dir, self.cfg_dir, self.log_dir):
            d.mkdir(parents=True, exist_ok=True)

        self.sha_a = "a" * 40
        self.snap_a = build_release_snapshot(REPO_ROOT, self.releases_dir, self.sha_a)
        validate_release_snapshot(self.snap_a)
        # Mount ONLY bbx-runtime via releases/current first (proving headless runtime works WITHOUT bbx-conductor!)
        current = self.releases_dir / "current"
        os.symlink(str(self.snap_a), current)
        os.symlink(str(current / "bbx-runtime"), self.plugins_dir / "bbx-runtime")

        self.bbx_bin = self.plugins_dir / "bbx-runtime" / "bin" / "bbx"
        self.hook_bin = self.plugins_dir / "bbx-runtime" / "runtime" / "runtime_hook.py"

    def tearDown(self) -> None:
        try:
            subprocess.run(
                [sys.executable, "-B", "-c", "import sys; sys.path.insert(0, sys.argv[1]); from boxes.codex_runner import CodexRunner; CodexRunner().drain_pool(5.0)", str(REPO_ROOT)],
                env=self._env(),
                capture_output=True,
                timeout=10,
            )
        except Exception:
            pass
        self.listener.close()
        # Restore write bits on immutable snapshots before TemporaryDirectory cleanup
        for root, dirs, files in os.walk(self.tmp):
            try:
                os.chmod(root, 0o700)
            except OSError:
                pass
            for f in files:
                p = Path(root) / f
                if not p.is_symlink():
                    try:
                        os.chmod(p, 0o600)
                    except OSError:
                        pass
        self._short_tmp.cleanup()

    def _env(self, extra: dict[str, str] | None = None) -> dict[str, str]:
        env = dict(os.environ)
        env.update({
            "HOME": str(self.home),
            "CODEX_BIN": str(self.fake_bin),
            "BBX_PROXY_HOST": "127.0.0.1",
            "BBX_PROXY_PORT": str(self.listener.port),
            "CODEX_BLACKBOX_CONFIG_DIR": str(self.cfg_dir),
            "BBX_LOG_DIR": str(self.log_dir),
            "CODEX_BLACKBOX_LOG_DIR": str(self.log_dir),
        })
        if extra:
            env.update(extra)
        return env

    def _run_bbx(self, *args: str, extra_env: dict[str, str] | None = None, stdin: str | None = None) -> tuple[int, dict]:
        proc = subprocess.run(
            [sys.executable, "-B", str(self.bbx_bin), *args],
            input=stdin,
            env=self._env(extra_env),
            capture_output=True,
            text=True,
            timeout=60,
        )
        out = proc.stdout.strip().splitlines()[-1]
        return proc.returncode, json.loads(out)

    def _local_bbx(self, rt, *args: str, expected_code: int = 0) -> dict:
        with redirect_stdout(StringIO()) as stdout:
            code = bbx_main(args, container=rt)
        receipt = json.loads(stdout.getvalue())
        self.assertEqual(code, expected_code, receipt)
        return receipt

    def _run_hook(self, event: str, stdin_text: str) -> tuple[int, str]:
        proc = subprocess.run(
            [sys.executable, "-B", str(self.hook_bin), "--event", event],
            input=stdin_text,
            env=self._env(),
            capture_output=True,
            text=True,
            timeout=15,
        )
        return proc.returncode, proc.stdout.strip()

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

    def test_work_single_intent_and_agy_session(self) -> None:
        repo = self.tmp / "single"
        start = init_repo(repo)
        session = self.home / ".gemini/antigravity/brain/Plan_1"
        session.mkdir(parents=True)
        intent = "-SLICE_TARGET=README.md with 'single' and \"double\" quotes\nsecond line"
        code, work = self._run_bbx(
            "work", str(repo), "--branch", "feat/readme", f"--intent={intent}",
            "--verify-cmd", "test -s README.md", "--context-refs", "README.md, AGENTS.md",
            "--agy-session", session.name,
        )
        self.assertEqual(code, 0, work)
        self.assertEqual(work["base_sha"], start)
        self.assertEqual(work["changed_files"], ["README.md"])
        self.assertIn("README.md", work["diff_stat"])
        self.assertEqual(git(repo, "rev-parse", "HEAD").stdout.strip(), start)
        _, status = self._run_bbx("status", str(repo), work["run_id"], "s1")
        run = status["run"]
        spec = run["slices"]["s1"]["spec"]
        self.assertEqual((run["goal"], spec["intent"]), (intent, intent))
        self.assertEqual(spec["scope"], {"allowed": ["**"], "protected": []})
        self.assertEqual(spec["context_refs"], ["README.md", "AGENTS.md"])
        self.assertEqual(spec["agy_session_dir"], str(session))

        instructions = self.tmp / "instructions.txt"
        instructions.write_text("Keep the original instructions.", encoding="utf-8")
        code, executed = self._run_bbx(
            "exec", str(repo), "--prompt-text", "ECHO_INSTRUCTIONS",
            "--instructions", str(instructions), "--agy-session", str(session),
        )
        self.assertEqual(code, 0, executed)
        guidance, previous = executed["raw_text"].splitlines()
        for part in (str(session), "scratch/", "primary-source plan artifacts", "never modify"):
            self.assertIn(part, guidance)
        self.assertEqual(previous, instructions.read_text(encoding="utf-8"))

        alias = session.with_name("linked")
        alias.symlink_to(session, target_is_directory=True)
        for rejected in ("missing", alias.name, str(self.tmp), f"{session}/../{session.name}"):
            with self.subTest(rejected=rejected):
                code, result = self._run_bbx(
                    "exec", str(repo), "--prompt-text", "Read", "--agy-session", rejected,
                )
                self.assertEqual((code, result["code"]), (2, "AGY_SESSION_NOT_FOUND"))

    def test_work_race_with_protected_path_and_shared_validation(self) -> None:
        repo = self.tmp / "race"
        init_repo(repo)
        code, work = self._run_bbx(
            "work", str(repo), "--branch", "feat/race", "--intent", "SLICE_TARGET=winner.txt RACE_WORKERS=2",
            "--verify-cmd", "test -s winner.txt", "--allow", "winner.txt,README.md",
            "--protect", '["README.md"]', "--race", "2",
        )
        self.assertEqual(code, 0, work)
        self.assertEqual(work["changed_files"], ["winner.txt"])
        [result] = work["results"]
        self.assertEqual(result["race_winner"], 1)
        self.assertEqual(len(result["race_candidates"]), 2)
        _, status = self._run_bbx("status", str(repo), work["run_id"], "s1")
        self.assertEqual(status["run"]["slices"]["s1"]["spec"]["scope"]["protected"], ["README.md"])

        slices = [{"slice_id": sid, "intent": "Write", "scope": {"allowed": ["winner.txt"]}}
                  for sid in ("a", "b")]
        for args, detail in (
            (("work", str(repo), "--branch", "feat/multi", "--slices", json.dumps(slices), "--race", "2"),
             "--race conflicts"),
            (("work", str(repo), "--branch", "feat/no-verifier", "--intent", "Write"), "requires --verify-cmd"),
            (("run", str(repo), "batch", "s1", "--race", "2", "--continue"), "conflicts with --continue"),
            (("update-spec", str(repo), "batch", "s1", "--patch", '{"scope":{"allowed":[]}}'),
             "requires both allowed and protected"),
        ):
            with self.subTest(args=args):
                code, failed = self._run_bbx(*args)
                self.assertEqual((code, failed["code"]), (2, "INVALID_ARGUMENTS"))
                self.assertIn(detail, failed["error"])
        code, failed = self._run_bbx(
            "update-spec", str(repo), "batch", "s1", "--patch", "-", stdin='{"scope":{"allowed":[]}}',
        )
        self.assertEqual((code, failed["code"]), (2, "INVALID_ARGUMENTS"))

    def test_branch_plan_work_review_repair_sync_and_cleanup(self) -> None:
        repo = self.tmp / "delivery"
        base = init_repo(repo, {"README.md": "original\n", "frozen.txt": "reserved\n"})
        session = self.home / ".gemini/antigravity/brain/delivery"
        session.mkdir(parents=True)
        plan = session / "plan.md"
        plan.write_text("Deliver feature.txt with a checked result.\n", encoding="utf-8")
        rt = build_runtime(config_dir=self.cfg_dir, log_dir=self.log_dir)
        args = (str(repo), "--branch", "feat/delivery")
        gate = "test -s feature.txt"
        self.enterContext(patch.dict(os.environ, {"HOME": str(self.home)}))
        branch = self._local_bbx(rt, "branch", *args, "--plan", str(plan), "--gate", gate,
                                 "--protect", '["README.md"]')
        child = Path(branch["child_wt"])
        self.assertEqual(branch["contract"]["agy_session_dir"], str(session))
        self.assertEqual(branch["contract"]["plan"], str(plan))
        payloads = []

        def turn(request: TurnRequest) -> TurnResult:
            envelope = json.loads(request.prompt)
            cwd = Path(request.cwd)
            payloads.append(envelope)
            self.assertEqual(envelope["plan"], str(plan))
            self.assertNotIn("goal", envelope)
            if request.sandbox == "worktree":
                self.assertNotIn("gate", envelope)
                self.assertEqual(envelope["verify_cmd"], gate)
                prior = envelope.get("prior_review")
                text = "fixed" if prior else "draft"
                if prior:
                    self.assertEqual(json.loads(Path(prior).read_bytes())["verdict"], "ISSUES_FOUND")
                (cwd / "feature.txt").write_text(text + "\n", encoding="utf-8")
                commit_file(cwd, "feature.txt")
                return TurnResult(True, 0, worker_state="completed")
            self.assertEqual(request.sandbox, "cow")
            self.assertNotEqual(cwd, child)
            self.assertEqual(git(cwd, "rev-parse", "HEAD").stdout.strip(), envelope["head_sha"])
            self.assertEqual(git(cwd, "rev-parse", "refs/heads/main").stdout.strip(), envelope["main_base_sha"])
            self.assertIn("1 file changed", envelope["diff_stat"])
            self.assertEqual(envelope["gate"], gate)
            self.assertIn("strictly read-only", request.instructions)
            self.assertIn("verdict", request.output_schema["required"])
            subprocess.run(["sh", "-c", envelope["gate"]], cwd=cwd, check=True)
            verdict = "PASS" if (cwd / "feature.txt").read_text().strip() == "fixed" else "ISSUES_FOUND"
            return TurnResult(True, 0, raw_text=json.dumps({"verdict": verdict, "intent_aligned": True}))

        with patch.object(rt.runner, "run_turn", side_effect=turn):
            initial = self._local_bbx(rt, "work", *args, "--verify-cmd", gate)
            first = self._local_bbx(rt, "review", *args)
            self.assertEqual((first["verdict"], first["round"], first["repo_head_sha"], first["main_base_sha"]),
                             ("ISSUES_FOUND", 1, initial["head_sha"], base))
            report = session / "scratch" / "bbx-reviews" / branch["instance_id"] / "r1.json"
            self.assertEqual(first["out"], str(report))
            self.assertEqual(S_IMODE(report.stat().st_mode), 0o400)
            fixed = self._local_bbx(rt, "work", *args, "--verify-cmd", gate)
            second = self._local_bbx(rt, "review", *args)
            self.assertEqual((second["verdict"], second["round"], second["repo_head_sha"]), ("PASS", 2, fixed["head_sha"]))
            self.assertEqual(payloads[2]["prior_review"], str(report))
            self.assertEqual(payloads[3]["prior_review"], str(report))

            (repo / "upstream.txt").write_text("upstream\n", encoding="utf-8")
            git(repo, "add", "upstream.txt")
            git(repo, "commit", "-m", "Advance main")
            main = _git.head(repo)
            [status] = self._local_bbx(rt, "status", str(repo))["branches"]
            self.assertEqual(status["review_status"], "MAIN_DRIFTED")
            git(child, "merge", "--no-edit", "main")
            third = self._local_bbx(rt, "review", *args)
            self.assertEqual((third["verdict"], third["round"], third["main_base_sha"]), ("PASS", 3, main))
            self.assertEqual(third["repo_head_sha"], _git.head(child))
            self.assertEqual(payloads[-1]["prior_review"], second["out"])

        merged = self._local_bbx(rt, "merge-main", str(repo), "feat/delivery", third["repo_head_sha"], "--cleanup")
        self.assertTrue(merged["ok"])
        self.assertEqual(_git.head(repo), third["repo_head_sha"])
        self.assertFalse(child.exists())
        self.assertEqual(self._local_bbx(rt, "status", str(repo))["branches"], [])
        self.assertEqual(sorted(path.name for path in report.parent.glob("r*.json")), ["r1.json", "r2.json", "r3.json"])

    def test_goal_only_batch_review_and_upsert_enforce_latest_protection(self) -> None:
        repo = self.tmp / "goal-only"
        init_repo(repo, {"README.md": "original\n", "frozen.txt": "reserved\n"})
        rt = build_runtime(config_dir=self.cfg_dir, log_dir=self.log_dir)
        branch = "feat/batch-goal"
        args = (str(repo), "--branch", branch)
        goal = "Deliver the two batch outputs"
        gate = "test -s one.txt && test -s two.txt"
        self.enterContext(patch("tempfile.tempdir", str(self.tmp)))
        initial = self._local_bbx(rt, "branch", *args, "--goal", goal, "--gate", gate, "--protect", "README.md")
        slices = [{"slice_id": sid, "scope": {"allowed": [f"{sid}.txt"]}} for sid in ("one", "two")]
        envelopes = []
        workers_ready = Barrier(len(slices))

        def turn(request: TurnRequest) -> TurnResult:
            envelope = json.loads(request.prompt)
            envelopes.append(envelope)
            self.assertEqual(envelope["goal"], goal)
            self.assertNotIn("plan", envelope)
            cwd = Path(request.cwd)
            if request.sandbox == "worktree":
                workers_ready.wait(timeout=10)
                self.assertNotIn("intent", envelope)
                self.assertEqual(envelope["verify_cmd"], "true")
                self.assertEqual(envelope["scope"]["protected"], ["README.md"])
                filename = envelope["slice_id"] + ".txt"
                (cwd / filename).write_text(filename + "\n", encoding="utf-8")
                commit_file(cwd, filename)
                return TurnResult(True, 0, worker_state="completed")
            subprocess.run(["sh", "-c", envelope["gate"]], cwd=cwd, check=True)
            return TurnResult(True, 0, raw_text='{"verdict":"PASS","intent_aligned":true}')

        with patch.object(rt.runner, "run_turn", side_effect=turn):
            work = self._local_bbx(rt, "work", *args, "--slices", json.dumps(slices), "--verify-cmd", "true")
            first = self._local_bbx(rt, "review", *args)
            self.assertEqual(first["verdict"], "PASS")
            updated = self._local_bbx(rt, "branch", *args, "--goal", goal, "--gate", gate,
                                      "--protect", "README.md,frozen.txt")
            self.assertEqual(updated["instance_id"], initial["instance_id"])
            self.assertEqual(updated["contract_version"], initial["contract_version"] + 1)
            result = self._local_bbx(rt, "review", *args)
            self.assertEqual(result["round"], 2)
            self.assertEqual(envelopes[-1]["protect"], ["README.md", "frozen.txt"])
        self.assertEqual(sorted(envelope["slice_id"] for envelope in envelopes if "slice_id" in envelope), ["one", "two"])
        self.assertEqual(envelopes[-1]["prior_review"], first["out"])

        leader = f"[SUBAGENT_LOCK role=squad_lead branch={branch} repo={repo} protect=README.md,hold.txt]"
        for tool, operands, expected in (
            ("edit_file", {"path": "frozen.txt"}, "deny"),
            ("run_command", {"commandLine": "git add frozen.txt"}, "deny"),
            ("bbx_work", {"repo": str(repo), "branch": branch, "verify_cmd": "true"}, "deny"),
            ("bbx_work", {"repo": str(repo), "branch": branch, "verify_cmd": "true", "protect": ["hold.txt"]}, "allow"),
            ("bbx_update_spec", {"repo": str(repo), "run_id": work["run_id"], "slice_id": "one", "patch": {
                "scope": {"allowed": ["one.txt"], "protected": ["README.md", "hold.txt"]},
            }}, "deny"),
        ):
            with self.subTest(tool=tool, operands=operands):
                code, out = self._run_hook("PreToolUse", json.dumps({
                    "cwd": updated["child_wt"], "lastUserInput": leader, "toolCall": {"name": tool, "args": operands},
                }))
                self.assertEqual(code, 0, out)
                self.assertEqual(json.loads(out)["decision"], expected, out)

    def test_standalone_work_review_export_and_invalid_review_receipt(self) -> None:
        repo = self.tmp / "standalone"
        init_repo(repo)
        plan = self.tmp / "plan.md"
        plan.write_text("Deliver standalone.txt.\n", encoding="utf-8")
        rt = build_runtime(config_dir=self.cfg_dir, log_dir=self.log_dir)
        args = (str(repo), "--branch", "feat/standalone")
        gate = "test -s standalone.txt"
        self.enterContext(patch("tempfile.tempdir", str(self.tmp)))
        code, work = self._run_bbx("work", *args, "--intent", "SLICE_TARGET=standalone.txt", "--plan", str(plan),
                                   "--protect", "README.md", "--verify-cmd", gate)
        self.assertEqual(code, 0, work)
        child = Path(work["child_wt"])
        self.assertEqual(self._local_bbx(rt, "review", *args, "--gate", gate, "--focus", "Review standalone",
                                        "--out", str(child / "review.json"), expected_code=2)["code"],
                         "HOST_PATH_DISALLOWED")
        self.assertFalse((child / "review.json").exists())
        template = child / "README.md"
        self.assertEqual(self._local_bbx(rt, "exec", str(child), "--prompt-text", "Inspect",
                                        "--instructions", str(template), expected_code=2)["code"],
                         "HOST_PATH_DISALLOWED")
        self.assertEqual(self._local_bbx(rt, "update-spec", str(repo), work["run_id"], "s1",
                                        "--patch", '{"verify_cmd":"cat ~/.netrc"}', expected_code=2)["code"],
                         "VERIFY_CMD_DISALLOWED")
        export = self.tmp / "out" / "review.json"
        review_args = ("review", *args, "--gate", gate, "--protect", "README.md", "--out", str(export))
        with patch.object(rt.runner, "run_turn", return_value=TurnResult(True, 0, raw_text='{"intent_aligned":true}')):
            denied = self._local_bbx(rt, *review_args, "--focus", "Review standalone", expected_code=1)
        self.assertEqual(denied["code"], "INVALID_REVIEW_REPORT")
        self.assertFalse(export.exists())
        [status] = self._local_bbx(rt, "status", str(repo))["branches"]
        self.assertFalse(status["configured"])
        self.assertEqual(status["review_status"], "UNREVIEWED")
        self.assertIsNone(status["latest_review"])

        def turn(request: TurnRequest) -> TurnResult:
            envelope = json.loads(request.prompt)
            self.assertEqual(envelope["plan"], str(plan))
            self.assertEqual(envelope["gate"], gate)
            self.assertEqual(envelope["protect"], ["README.md"])
            self.assertNotIn("goal", envelope)
            self.assertNotIn("prior_review", envelope)
            return TurnResult(True, 0, raw_text='{"verdict":"PASS","intent_aligned":true}')

        with patch.object(rt.runner, "run_turn", side_effect=turn):
            accepted = self._local_bbx(rt, *review_args, "--plan", str(plan))
        self.assertEqual((accepted["round"], accepted["verdict"], accepted["out"]), (1, "PASS", str(export)))
        self.assertEqual(Path(accepted["out_path"]).read_bytes(), export.read_bytes())

    def test_old_batches_land_by_actual_changes_after_protection_upsert(self) -> None:
        repo = self.tmp / "upsert"
        init_repo(repo, {"README.md": "locked\n", "held.txt": "held\n", "frozen.txt": "reserved\n"})
        rt = build_runtime(config_dir=self.cfg_dir, log_dir=self.log_dir)
        branch = "feat/upsert"
        branch_args = ("branch", str(repo), "--branch", branch, "--goal", "Deliver", "--gate", "true")
        self._local_bbx(rt, *branch_args, "--protect", "held.txt")

        def batch(run_id, *paths):
            return rt.occ.batch_init(repo, branch=branch, run_id=run_id, slices=[
                {"slice_id": sid, "verify_cmd": "true", "scope": {"allowed": [name], "protected": ["README.md"]}}
                for sid, name in paths
            ])

        def worker(request):
            payload = json.loads(request.prompt)
            filename, = payload["scope"]["allowed"]
            cwd = Path(request.cwd)
            (cwd / filename).write_text("delivered\n", encoding="utf-8")
            commit_file(cwd, filename)
            return TurnResult(True, 0, worker_state="completed")

        batch("safe", ("one", "safe.txt"))
        batch("blocked", ("one", "frozen.txt"))
        batch("repair", ("one", "repair.txt"), ("two", "other.txt"))
        with patch.object(rt.runner, "run_turn", side_effect=worker):
            for run_id in ("safe", "blocked"):
                self.assertTrue(rt.occ.run_slice(repo, run_id, "one", auto_stage=True)["staged"])
        updated = self._local_bbx(rt, *branch_args, "--protect", "held.txt,frozen.txt")
        child = Path(updated["child_wt"])
        login = f"[SUBAGENT_LOCK role=squad_lead branch={branch} repo={repo} protect=README.md]"

        def decision(tool, **args):
            code, out = self._run_hook("PreToolUse", json.dumps({
                "cwd": str(child), "lastUserInput": login,
                "toolCall": {"name": tool, "args": {"repo": str(repo), **args}},
            }))
            self.assertEqual(code, 0, out)
            return json.loads(out)["decision"]

        for run_id in ("safe", "blocked"):
            self.assertEqual(decision("bbx_status", run_id=run_id), "allow")
            self.assertEqual(decision("bbx_land_batch", run_id=run_id), "allow")
        self.assertEqual(decision("bbx_status", run_id="unknown"), "deny")
        self.assertTrue(self._local_bbx(rt, "land-batch", str(repo), "safe")["advanced"])
        blocked = self._local_bbx(rt, "land-batch", str(repo), "blocked", expected_code=1)
        self.assertEqual(blocked["code"], "GIT_FENCE_DENY")
        self.assertEqual((child / "frozen.txt").read_text(encoding="utf-8"), "reserved\n")

        update = {"run_id": "repair", "slice_id": "one"}
        self.assertEqual(decision("bbx_update_spec", **update, patch={"verify_cmd": "true"}), "deny")
        patch_scope = {"scope": {"allowed": ["repair.txt"], "protected": ["README.md", "frozen.txt"]}}
        self.assertEqual(decision("bbx_update_spec", **update, patch=patch_scope), "allow")
        self._local_bbx(rt, "update-spec", str(repo), "repair", "one", "--patch", json.dumps(patch_scope))
        self.assertEqual(decision("bbx_update_spec", **update, patch={"verify_cmd": "true"}), "allow")
        self.assertEqual(decision("bbx_update_spec", run_id="repair", slice_id="two",
                                  patch={"verify_cmd": "true"}), "deny")

    def test_exec_and_review_exports_cannot_replace_an_archived_report(self) -> None:
        repo = self.tmp / "archive"
        init_repo(repo)
        rt = build_runtime(config_dir=self.cfg_dir, log_dir=self.log_dir)
        branch_args = (str(repo), "--branch", "feat/archive")
        self._local_bbx(rt, "branch", *branch_args, "--goal", "Deliver", "--gate", "true")
        self.enterContext(patch("tempfile.tempdir", str(self.tmp)))
        with patch.object(rt.runner, "run_turn", return_value=TurnResult(
            True, 0, raw_text='{"verdict":"PASS","intent_aligned":true}',
        )) as run:
            record = self._local_bbx(rt, "review", *branch_args)
            archive = Path(record["out_path"])
            report = archive.read_bytes()
            alias = self.tmp / "reports"
            alias.symlink_to(archive.parent.parent, target_is_directory=True)
            for output in (archive, alias / archive.parent.name / archive.name):
                with self.subTest(output=output):
                    for args in (("exec", str(repo), "--prompt-text", "Export"), ("review", *branch_args)):
                        result = self._local_bbx(rt, *args, "--out", str(output), expected_code=2)
                        self.assertEqual(result["code"], "HOST_PATH_DISALLOWED")
            run.assert_called_once()
            self.assertEqual(archive.read_bytes(), report)

    def test_work_dirty_delivery_and_reverify_pending_stage(self) -> None:
        repo = self.tmp / "recover"
        init_repo(repo)
        occ = build_runtime(config_dir=self.cfg_dir, log_dir=self.log_dir).occ
        branch = "feat/dirty"
        child = Path(occ.child_create(repo, branch).child_wt)
        dirty = child / "untracked.txt"
        dirty.touch()
        args = (
            "work", str(repo), "--branch", branch, "--run-id", "dirty",
            "--intent", "SLICE_TARGET=ready.txt", "--verify-cmd", "test -s ready.txt",
        )
        code, failed = self._run_bbx(*args)
        self.assertEqual((code, failed["code"], failed["run_id"], failed["child_wt"]),
                         (1, "DIRTY_WORKTREE", "dirty", str(child)))
        self.assertTrue(failed["results"][0]["staged"])
        dirty.unlink()
        code, recovered = self._run_bbx(*args)
        self.assertEqual(code, 0, recovered)
        self.assertTrue(recovered["results"][0]["reused_staged"])

        occ.batch_init(
            repo, branch="feat/pending", goal="Pending publish", run_id="pending",
            slices=[{"slice_id": "one", "intent": "SLICE_TARGET=next.txt", "verify_cmd": "test -s next.txt",
                     "scope": {"allowed": ["next.txt"]}}],
        )
        code, attempt = self._run_bbx("run", str(repo), "pending", "one")
        self.assertEqual(code, 0, attempt)
        staged_ref = _git.staged_ref("pending", "one")
        publish = _git.publish_ref

        def interrupt(repo_path, ref, oid):
            publish(repo_path, ref, oid)
            if ref == staged_ref:
                raise KeyboardInterrupt

        with patch.object(_git, "publish_ref", side_effect=interrupt), self.assertRaises(KeyboardInterrupt):
            occ.reverify_slice(repo, "pending", "one", auto_stage=True, expect_round=1)
        resume = ("reverify", str(repo), "pending", "one", "--auto-stage", "--expect-round")
        code, stale = self._run_bbx(*resume, "1")
        self.assertEqual((code, stale["code"]), (1, "ROUND_CONFLICT"))
        code, result = self._run_bbx(*resume, "2")
        self.assertEqual(code, 0, result)
        self.assertTrue(result["resumed_pending_stage"])
        self.assertEqual((result["staged_oid"], result["round_id"]), (attempt["head_sha"], "r2"))

    def test_snapshot_blocked_slice_recovery_and_pre_tool_guard(self) -> None:
        repo = self.tmp / "blocked"
        start = init_repo(repo, {".gitignore": "node_modules/\ndist/\n"})
        branch, run_id, slice_id = "feat/blocked", "blocked", "s1"
        target = "ready.txt"
        code, work = self._run_bbx(
            "work", str(repo), "--branch", branch, "--run-id", run_id,
            "--intent", f"SLICE_TARGET={target} BLOCK_WITH_IGNORED_ARTIFACTS",
            "--allow", target, "--verify-cmd", "./missing-verifier",
        )
        self.assertEqual(code, 1, work)
        self.assertEqual(work["failed_slices"], [slice_id])
        [blocked] = work["results"]
        self.assertEqual((blocked["round_id"], blocked["worker_state"]), ("r1", "blocked"))
        self.assertNotIn("spec", blocked)
        self.assertTrue(blocked["fence_ok"], blocked)
        self.assertFalse(blocked["staged"], blocked)
        pinned = blocked["pinned_oid"]
        self.assertEqual(blocked["delta_commits"], [pinned])
        self.assertEqual(blocked["touched_paths"], [target])
        self.assertEqual(git(repo, "rev-parse", "HEAD").stdout.strip(), start)

        code, status = self._run_bbx("status", str(repo), run_id, slice_id)
        self.assertEqual(code, 0, status)
        wt = Path(status["run"]["slices"][slice_id]["wt_real"])
        child_wt = Path(work["child_wt"])
        self.assertEqual(child_wt.parent.name, "children")
        artifacts = ["node_modules/pkg/a.js", "node_modules/pkg/.gitignore", "packages/a/dist/out.js"]
        self.assertTrue(all((wt / path).is_file() for path in artifacts))
        self.assertEqual(git(wt, "check-ignore", "--", *artifacts).stdout.splitlines(), artifacts)

        ledger = FactLedger(self.log_dir)
        rows, cursor = ledger.read_outbound_allowlist_batch()
        self.assertEqual([row["action"] for row in rows if row["component"] == "codex_runner"],
                         ["turn_complete"])

        reverify_args = ("reverify", str(repo), run_id, slice_id, "--auto-stage")
        coordinator = "Recover the blocked slice"
        squad_lead = f"[SUBAGENT_LOCK role=squad_lead branch={branch} repo={repo}]"
        cli = ["python3", "-B", str(self.bbx_bin)]
        for user_input, tool, args, expected in (
            (coordinator, "run_command", {"commandLine": join(["rm", "-rf", str(wt / ".task-tmp")])}, "deny"),
            (coordinator, "run_command", {"commandLine": join([
                *cli, "exec", str(repo), "--prompt-text", "Inspect", "--out", str(wt / "out.md"),
            ])}, "deny"),
            (coordinator, "edit_file", {"path": str(child_wt / target)}, "allow"),
            (squad_lead, "run_command", {"commandLine": join([*cli, *reverify_args])}, "allow"),
        ):
            with self.subTest(tool=tool, args=args):
                code, out = self._run_hook("PreToolUse", json.dumps({
                    "cwd": str(repo),
                    "workspace": str(repo),
                    "lastUserInput": user_input,
                    "toolCall": {"name": tool, "args": args},
                }))
                self.assertEqual(code, 0, out)
                decision = json.loads(out)
                self.assertEqual(decision["decision"], expected, decision)
                if expected == "deny":
                    self.assertIn("slice worktrees are read-only", decision["reason"])

        verify_cmd = f"grep -qx 'delivered {target}' {target}"
        code, updated = self._run_bbx(
            "update-spec", str(repo), run_id, slice_id, "--patch", json.dumps({"verify_cmd": verify_cmd}),
        )
        self.assertEqual(code, 0, updated)
        self.assertEqual(updated["spec_version"], blocked["spec_version"] + 1)
        self.assertEqual(updated["spec"], {**status["run"]["slices"][slice_id]["spec"], "verify_cmd": verify_cmd})
        code, recovered = self._run_bbx(*reverify_args)
        self.assertEqual(code, 0, recovered)
        self.assertEqual((recovered["round_id"], recovered["dispatch_kind"]), ("r2", "reverify"))
        self.assertTrue(recovered["clean"] and recovered["verify"]["ok"], recovered)
        self.assertTrue(recovered["staged"], recovered)
        self.assertEqual(recovered["staged_oid"], pinned)
        self.assertTrue(all((wt / path).is_file() for path in artifacts))

        code, landed = self._run_bbx("land-batch", str(repo), run_id, "--handoff")
        self.assertEqual(code, 0, landed)
        self.assertTrue(landed["advanced"], landed)
        self.assertFalse(landed["partial"], landed)
        self.assertEqual(landed["mode"], "handoff")
        landed_oid = landed["landed_oid"]
        code, merged = self._run_bbx("merge-main", str(repo), branch, landed_oid)
        self.assertEqual(code, 0, merged)
        self.assertEqual(git(repo, "symbolic-ref", "--short", "HEAD").stdout.strip(), "main")
        self.assertEqual(git(repo, "rev-parse", "HEAD").stdout.strip(), landed_oid)
        self.assertEqual(git(repo, "diff", "--name-only", start, landed_oid).stdout.splitlines(), [target])
        self.assertEqual((repo / target).read_text(encoding="utf-8"), f"delivered {target}\n")
        self.assertEqual(git(repo, "status", "--porcelain").stdout, "")
        self.assertFalse(any((repo / path).exists() for path in artifacts))

        rows, _ = ledger.read_outbound_allowlist_batch(since_cursor=cursor)
        self.assertEqual([row for row in rows if row["component"] == "codex_runner"], [])
        validate_release_snapshot(self.snap_a)

    def test_post_tool_merge_requires_success_evidence(self) -> None:
        repo = self.tmp / "post"
        init_repo(repo)
        code, work = self._run_bbx(
            "work", str(repo), "--branch", "feat/probe", "--intent", "SLICE_TARGET=done.txt",
            "--verify-cmd", "test -s done.txt",
        )
        self.assertEqual(code, 0, work)
        sha = work["head_sha"]
        code, merged = self._run_bbx("merge-main", str(repo), "probe", sha)
        self.assertEqual(code, 0, merged)
        git(repo, "branch", "feat/another", sha)
        code, failed = self._run_bbx("merge-main", str(repo), "feat/another", sha)
        self.assertNotEqual(code, 0, failed)
        self.assertEqual(failed["code"], "MERGE_RECORD_CONFLICT")
        arguments = {"repo": str(repo), "branch": "feat/probe", "verified_sha": sha}
        lazy = {"name": "call_mcp_tool", "args": {
            "ServerName": "bbx", "ToolName": "bbx_merge_main", "Arguments": json.dumps(arguments),
        }}
        eager = {"name": "bbx-runtime_bbx_bbx_merge_main", "args": arguments}
        output = {"content": [{"type": "text", "text": json.dumps(merged)}], "isError": False}
        ledger = FactLedger(self.log_dir)
        for conversation, call, fields, marked in (
            ("host-error", lazy, {"error": "command failed", "toolResult": output}, False),
            ("error-with-receipt", eager, {"error": True}, False),
            ("mcp-error", eager, {"toolResult": {**output, "isError": True}}, False),
            ("unknown", {**eager, "args": {**arguments, "verified_sha": "f" * 40}}, {}, False),
            ("failed-merge", {**eager, "args": {**arguments, "branch": "feat/another"}}, {}, False),
            ("failed-cli-merge", {"name": "run_command", "args": {"commandLine": join([
                str(self.bbx_bin), "merge-main", str(repo), "feat/another", sha,
            ])}}, {}, False),
            ("lazy-success", lazy, {"toolResult": output}, True),
            ("eager-receipt", eager, {}, True),
            ("cli-receipt", {"name": "run_command", "args": {"commandLine": join([
                str(self.bbx_bin), "merge-main", str(repo), "refs/heads/feat/probe", sha,
            ])}}, {}, True),
        ):
            with self.subTest(conversation=conversation):
                payload = json.dumps({"conversationId": conversation, "cwd": str(repo), "toolCall": call, **fields})
                self.assertEqual(self._run_hook("PostToolUse", payload), (0, ""))
                self.assertEqual(ledger.has_preflight_event(f"merge_sess_{conversation}_{sha[:12]}"), marked)
                if marked:
                    cursor = ledger.current_tail_cursor()
                    self._run_hook("PostToolUse", payload)
                    self.assertEqual(ledger.current_tail_cursor(), cursor)

        pointers, _ = ledger.read_local_session_pointers()
        self.assertEqual({pointer.conversation_id for pointer in pointers},
                         {"lazy-success", "eager-receipt", "cli-receipt"})

    def test_post_tool_deduplicates_truncated_mcp_work_receipt(self) -> None:
        repo = self.tmp / "large-work"
        init_repo(repo)
        target = self.tmp / "large_work_cli.py"
        target.write_text(textwrap.dedent(f'''\
            import json
            import subprocess
            import sys

            if sys.argv[1:] == ["status", "--probe"]:
                print(json.dumps({{"contract_version": {CLI_CONTRACT_VERSION!r}}}))
                sys.exit(0)
            proc = subprocess.run([sys.executable, "-B", {str(self.bbx_bin)!r}, *sys.argv[1:]],
                                  check=True, stdout=subprocess.PIPE)
            receipt = json.loads(proc.stdout)
            prefix = {{"details": {{"preflight_event_id": "nested", "ok": False,
                                   "notes": ('中' + chr(34) + chr(92) + '}}],:') * 250_000}}}}
            print(json.dumps({{**prefix, **receipt, "exit_code": proc.returncode}}, ensure_ascii=False))
            '''), encoding="utf-8")
        entry = self.plugins_dir / "bbx-runtime" / "bin" / "bbx-mcp"
        arguments = {
            "repo": str(repo), "branch": "feat/large-work", "intent": "SLICE_TARGET=large.txt",
            "verify_cmd": "test -s large.txt",
        }
        with mcp_session(entry, self._env({"BBX_RUNTIME_BIN": str(target)})) as session:
            session.call("bbx_work", **arguments)
            result = session.receive(timeout=40)["result"]
        self.assertFalse(result["isError"], result)
        output = result["content"][0]["text"]
        self.assertLessEqual(len(output.encode("utf-8")), 1_048_576)
        receipt = json.loads(output)
        self.assertIs(receipt["ok"], True)
        self.assertEqual(receipt["exit_code"], 0)
        self.assertIs(receipt["truncated"], True)
        self.assertTrue(receipt["raw_preview"])
        self.assertRegex(receipt["run_id"], r"^[0-9a-f]{32}$")
        self.assertEqual(receipt["branch"], "feat/large-work")
        ledger = FactLedger(self.log_dir)
        rows, cursor = ledger.read_outbound_allowlist_batch()
        event = next(row for row in rows if row["event_id"] == receipt["preflight_event_id"])
        self.assertEqual(event["action"], "work")

        payload = json.dumps({
            "cwd": str(repo), "toolCall": {"name": "bbx_work", "args": arguments}, "toolResult": result,
        })
        for _ in range(2):
            self.assertEqual(self._run_hook("PostToolUse", payload), (0, ""))
            self.assertEqual(ledger.current_tail_cursor(), cursor)

        lead_transcript = self.home / ".gemini/antigravity/brain/lead-01/.system_generated/logs/transcript.jsonl"
        lead_payload = json.dumps({
            "cwd": str(repo),
            "conversationId": "lead-01",
            "transcriptPath": str(lead_transcript),
            "toolCall": {"name": "bbx_work", "args": arguments},
            "toolResult": result,
        })
        self.assertEqual(self._run_hook("PostToolUse", lead_payload), (0, ""))
        after_first_ptr = ledger.current_tail_cursor()
        self.assertNotEqual(after_first_ptr, cursor)
        self.assertEqual(self._run_hook("PostToolUse", lead_payload), (0, ""))
        self.assertEqual(ledger.current_tail_cursor(), after_first_ptr)

    def test_snapshot_batch_handoff_rebase_and_gc(self) -> None:
        hooks = self.snap_a / "bbx-runtime" / "hooks"
        for path in (hooks, hooks / "pre-commit", hooks / "commit-msg"):
            self.assertEqual(S_IMODE(path.stat().st_mode), 0o555)
        repo = self.tmp / "handoff"
        init_repo(repo, {SHARED_FILE: SHARED_CONTENT})
        branch = "feat/handoff"
        run_id = "handoff"
        slices = [
            {
                "slice_id": sid,
                "intent": f"SLICE_EDIT={SHARED_FILE}:2:{sid}",
                "scope": {"allowed": [SHARED_FILE]},
                "verify_cmd": f"test -s {SHARED_FILE}",
            }
            for sid in ("left", "right")
        ]
        batch_args = (
            "work", str(repo), "--branch", branch, "--goal", "Resolve a shared edit",
            "--run-id", run_id, "--slices", json.dumps(slices), "--head-start-sec", "0",
        )
        code, batch = self._run_bbx(*batch_args)
        self.assertEqual(code, 1, batch)
        _, init = self._run_bbx("status", str(repo), run_id)
        self.assertEqual([row["slice_id"] for row in batch["results"]], ["left", "right"])
        self.assertTrue(all(row["staged"] for row in batch["results"]), batch)
        original = batch["results"][1]["turn"]["session_id"]

        ledger = FactLedger(self.log_dir)
        rows, cursor = ledger.read_outbound_allowlist_batch()
        event = next(row for row in rows if row["event_id"] == batch["preflight_event_id"])
        self.assertEqual(event["component"], "worktree_occ")
        self.assertEqual(event["action"], "work")
        self.assertEqual(event["anomaly_type"], "VERIFY_CMD_FAILED")
        self.assertEqual(event["duration_ms"], batch["batch_wall_ms"])
        self.assertEqual(event["metrics"], {key: batch[key] for key in SCORECARD_METRICS})

        payload = {
            "cwd": str(repo),
            "lastUserInput": "Run the batch",
            "toolCall": {
                "name": "run_command",
                "args": {"commandLine": join(["python3", "-B", str(self.bbx_bin), *batch_args])},
            },
        }
        code, pre = self._run_hook("PreToolUse", json.dumps(payload))
        self.assertEqual(code, 0)
        self.assertEqual(json.loads(pre)["decision"], "allow")
        code, _ = self._run_hook("PostToolUse", json.dumps({**payload, "toolResult": json.dumps(batch)}))
        self.assertEqual(code, 0)
        self.assertEqual(ledger.read_outbound_allowlist_batch(since_cursor=cursor), ((), cursor))

        partial = batch["handoff"]
        self.assertTrue(partial["partial"])
        self.assertEqual(partial["conflicted_slices"], ["right"])
        code, resumed = self._run_bbx("run", str(repo), run_id, "right", "--rebase-target", "--auto-stage")
        self.assertEqual(code, 0, resumed)
        self.assertEqual(resumed["round_id"], "r2")
        self.assertTrue(resumed["fence_ok"] and resumed["staged"])
        self.assertEqual(resumed["turn"]["session_id"], original)
        workers = {Path(item["wt_real"]) for item in init["run"]["slices"].values()}
        right_wt = Path(init["run"]["slices"]["right"]["wt_real"])
        patch = right_wt / ".task-tmp" / "prior-slice.patch"
        self.assertIn("+right\n", patch.read_text(encoding="utf-8"))
        code, final = self._run_bbx("land-batch", str(repo), run_id, "--handoff")
        self.assertEqual(code, 0, final)
        self.assertFalse(final["partial"])
        code, merged = self._run_bbx("merge-main", str(repo), branch, final["landed_oid"])
        self.assertEqual(code, 0, merged)
        self.assertEqual(git(repo, "rev-parse", "HEAD").stdout.strip(), final["landed_oid"])
        self.assertEqual((repo / SHARED_FILE).read_text(encoding="utf-8").splitlines()[2], "left+right")
        code, gc = self._run_bbx("gc", str(repo), "--apply")
        self.assertEqual(code, 0, gc)
        self.assertEqual(gc.get("warnings", []), [])
        self.assertEqual(set(map(Path, gc["removed_clones"])), workers)
        self.assertFalse(any(path.exists() for path in workers))
        validate_release_snapshot(self.snap_a)

    def test_snapshot_numeric_options_and_failed_batch_telemetry(self) -> None:
        repo = self.tmp / "invalid-and-failed"
        init_repo(repo)
        work = ("work", str(repo), "--branch", "feat/invalid", "--intent", "one", "--verify-cmd", "true")
        for args in (
            ("run", str(repo), "batch", "one", "--max-attempts", "0"),
            (*work, "--max-attempts", "-1"),
            (*work, "--max-attempts", "1.5"),
            (*work, "--head-start-sec", "-0.5"),
            (*work, "--head-start-sec", "nan"),
            (*work, "--head-start-sec", "inf"),
        ):
            with self.subTest(args=args):
                code, invalid = self._run_bbx(*args)
                self.assertEqual((code, invalid["phase"], invalid["code"]), (2, "cli", "INVALID_ARGUMENTS"))

        slices = [{
            "slice_id": "one", "intent": "SLICE_TARGET=src/file.txt HEAL_VERIFY",
            "scope": {"allowed": ["src/**"]}, "verify_cmd": "grep -qx 'delivered src/file.txt' src/file.txt",
        }]
        code, batch = self._run_bbx(
            "work", str(repo), "--branch", "feat/failure", "--goal", "Fail verification",
            "--run-id", "batch", "--slices", json.dumps(slices), "--max-attempts", "1",
        )
        self.assertEqual(code, 1, batch)
        first = batch["results"][0]
        self.assertEqual(first["reason"], "VERIFY_NONZERO_EXIT")
        rows, _ = FactLedger(self.log_dir).read_outbound_allowlist_batch()
        event = next(row for row in rows if row["event_id"] == batch["preflight_event_id"])
        self.assertEqual((event["exit_code"], event["anomaly_type"]), (1, "VERIFY_CMD_FAILED"))
        code, fresh = self._run_bbx("run", str(repo), "batch", "one", "--continue", "--fresh-session", "--auto-stage")
        self.assertEqual(code, 0, fresh)
        self.assertTrue(fresh["staged"])
        self.assertIsNone(fresh["session_id"])
        self.assertNotEqual(fresh["turn"]["session_id"], first["turn"]["session_id"])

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

    def test_slices_file_merges_protect_and_rejects_disallowed_verify_commands(self) -> None:
        repo = self.tmp / "file-batch"
        init_repo(repo)
        slices_file = self.tmp / "slices.json"
        flat = {"intent": "SLICE_TARGET=one.txt", "scope": {"allowed": ["one.txt"], "protected": ["one.md"]}}
        nested = {"intent": "SLICE_TARGET=two.txt", "scope": {"allowed": ["two.txt"], "protected": ["two.md"]}}
        slices = [{"slice_id": "one", **flat}, {"slice_id": "two", "spec": nested}]
        slices_file.write_text(json.dumps(slices), encoding="utf-8")
        code, work = self._run_bbx(
            "work", str(repo), "--branch", "feat/file", "--slices-file", str(slices_file),
            "--protect", "README.md,one.md,README.md", "--verify-cmd", "true",
        )
        self.assertEqual(code, 0, work)
        code, status = self._run_bbx("status", str(repo), work["run_id"])
        self.assertEqual(code, 0, status)
        self.assertEqual(
            [item["spec"]["scope"]["protected"] for item in status["run"]["slices"].values()],
            [["one.md", "README.md"], ["two.md", "README.md", "one.md"]],
        )

        denied = "git push"
        nested["verify_cmd"] = denied
        slices_file.write_text(json.dumps(slices), encoding="utf-8")
        for mode in (
            ("--slices-file", str(slices_file), "--verify-cmd", "true"),
            ("--slices", json.dumps([{**slices[0], "verify_cmd": " "}]), "--verify-cmd", denied),
            ("--intent", "SLICE_TARGET=one.txt", "--verify-cmd", denied),
        ):
            with self.subTest(mode=mode[0]):
                code, receipt = self._run_bbx("work", str(repo), "--branch", "feat/denied", *mode)
                self.assertEqual((code, receipt["code"]), (2, "VERIFY_CMD_DISALLOWED"), receipt)
        _, status = self._run_bbx("status", str(repo))
        self.assertEqual([run["run_id"] for run in status["runs"]], [work["run_id"]])
        self.assertNotEqual(git(repo, "show-ref", "--verify", "refs/heads/feat/denied", check=False).returncode, 0)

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

    def test_2_five_slot_guard_and_fail_closed_hook_truth_table(self) -> None:
        # 1. Corrupt / empty PreToolUse stdin -> Fail-Closed deny; Stop -> exits 0
        code, empty_out = self._run_hook("PreToolUse", "")
        self.assertEqual(code, 0)
        self.assertEqual(json.loads(empty_out)["decision"], "deny")
        self.assertIn("HOOK_FAIL_CLOSED", json.loads(empty_out)["reason"])

        stop_code, stop_out = self._run_hook("Stop", "{corrupt-json")
        self.assertEqual(stop_code, 0)
        self.assertEqual(stop_out, "")

        # 2. Untrusted session (missing transcript & user input) -> deny edit_file & run_command
        for tool_name, args in (
            ("edit_file", {"path": str(self.tmp / "a.txt")}),
            ("run_command", {"commandLine": "ls -la"}),
        ):
            _, out = self._run_hook(
                "PreToolUse",
                json.dumps({"cwd": str(self.tmp), "toolCall": {"name": tool_name, "args": args}}),
            )
            self.assertEqual(json.loads(out)["decision"], "deny")

        # 3. Coordinator touching CODEX_SENSITIVE_PATHS (~/.codex/.env) -> unconditional deny
        _, sens_out = self._run_hook(
            "PreToolUse",
            json.dumps({
                "cwd": str(self.tmp),
                "lastUserInput": "Read env",
                "toolCall": {"name": "read_file", "args": {"path": str(self.home / ".codex" / ".env")}},
            }),
        )
        self.assertEqual(json.loads(sens_out)["decision"], "deny")

        # 4. Coordinator work is allowed and merge-main requires host confirmation.
        repo = self.tmp / "work-repo"
        repo.mkdir()
        _, batch_allow_out = self._run_hook(
            "PreToolUse",
            json.dumps({
                "cwd": str(repo),
                "lastUserInput": "Proceed",
                "toolCall": {
                    "name": "run_command",
                    "args": {
                        "commandLine": f"python3 -B {self.bbx_bin} work {repo} --branch feat/x --goal g --slices '[]'"
                    },
                },
            }),
        )
        self.assertEqual(json.loads(batch_allow_out)["decision"], "allow")

        ledger = FactLedger(self.log_dir)
        cursor = ledger.current_tail_cursor()
        verified_sha = "b" * 40
        merge_args = {"repo": str(repo), "branch": "feat/x", "verified_sha": verified_sha}
        tools = [
            ("bbx-runtime_bbx_bbx_merge_main", merge_args, "force_ask", "pre_tool_force_ask"),
            ("call_mcp_tool", {
                "ServerName": "bbx", "ToolName": "bbx_merge_main", "Arguments": json.dumps(merge_args),
            }, "force_ask", "pre_tool_force_ask"),
        ]
        for command, decision, action in (
            (join(["python3", "-B", str(self.bbx_bin), "merge-main", str(repo), "feat/x", verified_sha]),
             "force_ask", "pre_tool_force_ask"),
            (join(["python3", "-B", str(self.bbx_bin), "update-spec", str(repo), "run", "s1",
                   "--patch", '{"verify_cmd":"true"}']), "ask", "pre_tool_ask"),
            ("git push", "force_ask", "pre_tool_force_ask"),
            ("git merge feat/x", "force_ask", "pre_tool_force_ask"),
            ("git reset --hard", "force_ask", "pre_tool_force_ask"),
            ("git commit --am", "force_ask", "pre_tool_force_ask"),
            ("git commit -m --amend", "allow", None),
        ):
            tools.append(("run_command", {"commandLine": command}, decision, action))

        for tool_name, args, decision, action in tools:
            with self.subTest(tool=tool_name, args=args):
                code, out = self._run_hook("PreToolUse", json.dumps({
                    "cwd": str(repo),
                    "lastUserInput": "Proceed",
                    "toolCall": {"name": tool_name, "args": args},
                }))
                self.assertEqual(code, 0)
                self.assertEqual(json.loads(out)["decision"], decision)
                rows, cursor = ledger.read_outbound_allowlist_batch(since_cursor=cursor)
                self.assertEqual([row["action"] for row in rows], [action] if action else [])

    def test_3_headless_exec_wrapper_stripping_zero_event_polling_and_observer(self) -> None:
        repo = self.tmp / "exec-repo"
        init_repo(repo)
        prompt_text = "COW_MUTATE_PROBE please inspect."
        session = self.home / ".gemini/antigravity/brain/exec-test"
        session.mkdir(parents=True)
        out_file = self.tmp / "review_out.md"

        # CoW exec mutates inside CoW copy while leaving source repo untouched!
        code, exec_res = self._run_bbx(
            "exec",
            str(repo),
            "--sandbox",
            "cow",
            "--prompt-text", "-", "--agy-session", str(session),
            "--out",
            str(out_file),
            stdin=prompt_text,
        )
        self.assertEqual(code, 0, exec_res)
        self.assertFalse((repo / "cow_probe.txt").exists())
        self.assertEqual(out_file.read_text(encoding="utf-8"), "COW_OK")
        self.assertTrue(exec_res["preflight_event_id"])

        def _events_bytes() -> int:
            ev_dir = self.log_dir / "events"
            if not ev_dir.exists():
                return 0
            return sum(p.stat().st_size for p in ev_dir.glob("*.jsonl"))

        bytes_after_exec = _events_bytes()
        self.assertGreater(bytes_after_exec, 0)

        # Feed Antigravity-wrapped run_command output into PostToolUse -> preflight_event_id deduplicates (0 new bytes)!
        wrapped = textwrap.dedent(f"""\
            Created At: 2026-12-01T18:00:00+08:00
            Completed At: 2026-12-01T18:00:02+08:00
            Command exited with code 0.

            Command output:
            {json.dumps(exec_res)}
        """)
        self._run_hook(
            "PostToolUse",
            json.dumps({
                "cwd": str(repo),
                "workspace": str(repo),
                "toolCall": {
                    "name": "run_command",
                    "args": {"commandLine": f"ENV_TAG=1 python3 -B {self.bbx_bin} exec {repo} --prompt-text=- --agy-session {session}"},
                },
                "toolResult": wrapped,
            }),
        )
        self.assertEqual(_events_bytes(), bytes_after_exec)

        # Poll `bbx status --pool` 3 times -> returns live running pool AND 0 bytes added to events/*.jsonl!
        for _ in range(3):
            s_code, s_res = self._run_bbx("status", "--pool")
            self.assertEqual(s_code, 0)
            self.assertTrue(s_res["pool"]["running"])
        self.assertEqual(_events_bytes(), bytes_after_exec)
        code, probe = self._run_bbx("status", "--probe", "--stats")
        self.assertEqual(code, 0, probe)
        self.assertEqual(probe["contract_version"], CLI_CONTRACT_VERSION)
        self.assertTrue(probe["proxy_ok"] and probe["codex_bin"] and probe["pool"]["running"])
        self.assertGreater(probe["ledger_stats"]["total_events"], 0)
        code, failed_probe = self._run_bbx("status", "--stats", extra_env={"BBX_PROXY_HOST": "not-an-ip"})
        self.assertEqual((code, failed_probe["ok"], failed_probe["proxy_ok"]), (1, False, False))
        self.assertIn("ledger_stats", failed_probe)

        # Trigger one anomaly and verify pure 3-bundle snapshot + observer ro_query!
        self._run_hook("PreToolUse", "")
        self.assertGreater(_events_bytes(), bytes_after_exec)

        ro_query = self.snap_a / "bbx-observer/sidecars/bbx_observer/ro_query.py"
        ro_repo_proc = subprocess.run(
            [sys.executable, "-B", str(ro_query), "--repo", str(repo)],
            env=self._env(),
            capture_output=True,
            text=True,
            check=True,
        )
        self.assertEqual(len(json.loads(ro_repo_proc.stdout)["events"]), 1)

        ro_global_proc = subprocess.run(
            [sys.executable, "-B", str(ro_query)],
            env=self._env(),
            capture_output=True,
            text=True,
            check=True,
        )
        self.assertGreaterEqual(len(json.loads(ro_global_proc.stdout)["events"]), 2)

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
        # Restore write permissions inside env_root snapshots so tearDown cleans smoothly
        for r, _ds, fs in os.walk(env_root):
            os.chmod(r, 0o700)
            for fn in fs:
                fp = Path(r) / fn
                if not fp.is_symlink():
                    os.chmod(fp, 0o600)


    def test_5_astra_review_regressions_1_to_14(self) -> None:
        import time
        import tomllib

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

    def test_readonly_observer_ledger_end_to_end(self) -> None:
        repo = self.tmp / "observer-ledger"
        init_repo(repo)
        run_id, branch = "observer-run", "feat/observer"
        code, work = self._run_bbx(
            "work", str(repo), "--branch", branch, "--run-id", run_id,
            "--intent", "SLICE_TARGET=done.txt", "--verify-cmd", "test -s done.txt",
        )
        self.assertEqual(code, 0, work)
        verified_sha = work["head_sha"]
        code, merged = self._run_bbx("merge-main", str(repo), branch, verified_sha)
        self.assertEqual(code, 0, merged)

        def ledger_state() -> dict:
            return {
                path: (path.stat().st_mtime_ns, path.read_bytes() if path.is_file() else None)
                for root in (repo / ".git/bbx", self.log_dir)
                for path in root.rglob("*")
            }

        before = ledger_state()
        ro_script = self.snap_a / "bbx-observer/sidecars/bbx_observer/ro_query.py"
        out = json.loads(subprocess.check_output(
            [sys.executable, "-B", str(ro_script), "--repo", str(repo)],
            cwd=self.tmp, env=self._env(), text=True, timeout=15,
        ))
        self.assertEqual(ledger_state(), before)
        self.assertEqual(set(out), {"runs", "merges", "events"})
        self.assertEqual([row["run_id"] for row in out["runs"]], [run_id])
        self.assertEqual(out["runs"][0]["last_event"], "batch_landed")
        self.assertEqual(
            [(row["verified_sha"], row["main_after"]) for row in out["merges"]],
            [(verified_sha, verified_sha)],
        )
        self.assertIn(
            (merged["preflight_event_id"], "worktree_occ", "merge_main", 0),
            [(row["event_id"], row["component"], row["action"], row["exit_code"]) for row in out["events"]],
        )


if __name__ == "__main__":
    unittest.main()
