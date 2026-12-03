"""Tier-2 exported-snapshot assembly smoke tests for BBX V10."""

from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
import fcntl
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
import unittest

from assembly.build_release import build_release_snapshot, validate_release_snapshot
from boxes.fact_ledger import FactLedger
from tests.assembly.fixtures import (
    SCORECARD_METRICS, SHARED_CONTENT, SHARED_FILE, LoopbackListener, git, init_repo,
)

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

    def _run_bbx(self, *args: str, extra_env: dict[str, str] | None = None) -> tuple[int, dict]:
        proc = subprocess.run(
            [sys.executable, "-B", str(self.bbx_bin), *args],
            env=self._env(extra_env),
            capture_output=True,
            text=True,
            timeout=60,
        )
        out = proc.stdout.strip().splitlines()[-1]
        return proc.returncode, json.loads(out)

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
        code, init = self._run_bbx(
            "batch-init", str(repo), "--branch", branch, "--goal", "Resolve a shared edit",
            "--run-id", run_id, "--slices", json.dumps(slices),
        )
        self.assertEqual(code, 0, init)
        batch_args = ("run-batch", str(repo), run_id, "--auto-stage", "--head-start-sec", "0")
        code, batch = self._run_bbx(*batch_args)
        self.assertEqual(code, 0, batch)
        self.assertEqual([row["slice_id"] for row in batch["results"]], ["left", "right"])
        self.assertTrue(all(row["staged"] for row in batch["results"]), batch)
        original = batch["results"][1]["turn"]["session_id"]

        ledger = FactLedger(self.log_dir)
        rows, cursor = ledger.read_outbound_allowlist_batch()
        event = next(row for row in rows if row["event_id"] == batch["preflight_event_id"])
        self.assertEqual(event["component"], "worktree_occ")
        self.assertEqual(event["action"], "run_batch")
        self.assertEqual(event["anomaly_type"], "NONE")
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

        code, partial = self._run_bbx("land-batch", str(repo), run_id, "--handoff")
        self.assertEqual(code, 0, partial)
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
        for args in (
            ("run", str(repo), "batch", "one", "--max-attempts", "0"),
            ("run-batch", str(repo), "batch", "--max-attempts", "-1"),
            ("run-batch", str(repo), "batch", "--max-attempts", "1.5"),
            ("run-batch", str(repo), "batch", "--head-start-sec", "-0.5"),
            ("run-batch", str(repo), "batch", "--head-start-sec", "nan"),
            ("run-batch", str(repo), "batch", "--head-start-sec", "inf"),
        ):
            with self.subTest(args=args):
                code, invalid = self._run_bbx(*args)
                self.assertEqual((code, invalid["phase"], invalid["code"]), (2, "cli", "INVALID_ARGUMENTS"))

        slices = [{
            "slice_id": "one", "intent": "SLICE_TARGET=src/file.txt HEAL_VERIFY",
            "scope": {"allowed": ["src/**"]}, "verify_cmd": "grep -qx 'delivered src/file.txt' src/file.txt",
        }]
        code, init = self._run_bbx(
            "batch-init", str(repo), "--branch", "feat/failure", "--goal", "Fail verification",
            "--run-id", "batch", "--slices", json.dumps(slices),
        )
        self.assertEqual(code, 0, init)
        code, batch = self._run_bbx("run-batch", str(repo), "batch", "--max-attempts", "1")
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
                    "scope": {"allowed": ["mod_a/**"], "protected": ["README.md"]},
                    "verify_cmd": "test -f mod_a/hello.py",
                },
            },
            {
                "slice_id": "s2-mod-b",
                "spec": {
                    "intent": f"SLICE_TARGET=mod_b/world.py BARRIER={barrier_dir}",
                    "scope": {"allowed": ["mod_b/**"], "protected": ["README.md"]},
                    "verify_cmd": "test -f mod_b/world.py",
                },
            },
        ]
        code, init_res = self._run_bbx(
            "batch-init",
            str(repo),
            "--branch",
            "feat/parallel-smoke",
            "--goal",
            "Parallel OCC smoke",
            "--slices",
            json.dumps(slices),
        )
        self.assertEqual(code, 0, init_res)
        run_id = init_res["run_id"]

        def _exec_slice(sid: str) -> tuple[int, dict]:
            return self._run_bbx(
                "run",
                str(repo),
                run_id,
                sid,
                "--auto-stage",
                extra_env={"FAKE_CODEX_BARRIER_DIR": str(barrier_dir)},
            )

        with ThreadPoolExecutor(max_workers=2) as pool:
            f1 = pool.submit(_exec_slice, "s1-mod-a")
            f2 = pool.submit(_exec_slice, "s2-mod-b")
            c1, r1 = f1.result()
            c2, r2 = f2.result()

        self.assertEqual(c1, 0, r1)
        self.assertEqual(c2, 0, r2)
        self.assertTrue(r1["staged"])
        self.assertTrue(r2["staged"])
        # Both workers entered turn/start concurrently before either exited!
        self.assertEqual(len(list(barrier_dir.glob("entered-*"))), 2)

        code, landed = self._run_bbx("land-batch", str(repo), run_id)
        self.assertEqual(code, 0, landed)
        verified_sha = landed["landed_oid"]
        self.assertNotEqual(verified_sha, init_sha)

        # Verify SliceBindingLookup via real runtime_hook.py BEFORE cleanup removes worker clones!
        # Also verify squad_lead works from default host cwd=repo and can invoke bbx run without --continue!
        wt_s1 = init_res["run"]["slices"]["s1-mod-a"]["wt_real"]
        lock_msg = f"[SUBAGENT_LOCK role=squad_lead task=s1-mod-a wt={wt_s1} repo={repo}]"
        for subcmd in ("reverify", "run"):
            _, allow_out = self._run_hook(
                "PreToolUse",
                json.dumps({
                    "cwd": str(repo),
                    "workspace": str(repo),
                    "lastUserInput": lock_msg,
                    "toolCall": {
                        "name": "run_command",
                        "args": {"commandLine": f"python3 -B {self.bbx_bin} {subcmd} {repo} {run_id} s1-mod-a"},
                    },
                }),
            )
            self.assertEqual(json.loads(allow_out)["decision"], "allow")

        # Cross-slice attempt from s1 squad_lead targeting s2-mod-b MUST be denied!
        _, deny_out = self._run_hook(
            "PreToolUse",
            json.dumps({
                "cwd": wt_s1,
                "workspace": str(repo),
                "lastUserInput": lock_msg,
                "toolCall": {
                    "name": "run_command",
                    "args": {"commandLine": f"python3 -B {self.bbx_bin} reverify {repo} {run_id} s2-mod-b"},
                },
            }),
        )
        self.assertEqual(json.loads(deny_out)["decision"], "deny")

        code, merged = self._run_bbx("merge-main", str(repo), "feat/parallel-smoke", verified_sha, "--cleanup")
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

        # 4. Coordinator invoking bbx batch-init -> allow; bbx merge-main -> force_ask ("decision": "ask")
        _, batch_allow_out = self._run_hook(
            "PreToolUse",
            json.dumps({
                "cwd": str(self.tmp),
                "lastUserInput": "Proceed",
                "toolCall": {
                    "name": "run_command",
                    "args": {
                        "commandLine": f"python3 -B {self.bbx_bin} batch-init {self.tmp} --branch feat/x --goal g --slices '[]'"
                    },
                },
            }),
        )
        self.assertEqual(json.loads(batch_allow_out)["decision"], "allow")

        _, ask_out = self._run_hook(
            "PreToolUse",
            json.dumps({
                "cwd": str(self.tmp),
                "lastUserInput": "Merge now",
                "toolCall": {
                    "name": "run_command",
                    "args": {"commandLine": f"python3 -B {self.bbx_bin} merge-main {self.tmp} feat/x {'b'*40}"},
                },
            }),
        )
        self.assertEqual(json.loads(ask_out)["decision"], "ask")

    def test_3_headless_exec_wrapper_stripping_zero_event_polling_and_alerter(self) -> None:
        repo = self.tmp / "exec-repo"
        init_repo(repo)
        prompt_file = self.tmp / "prompt.md"
        prompt_file.write_text("COW_MUTATE_PROBE please inspect.", encoding="utf-8")
        out_file = self.tmp / "review_out.md"

        # CoW exec mutates inside CoW copy while leaving source repo untouched!
        code, exec_res = self._run_bbx(
            "exec",
            str(repo),
            "--sandbox",
            "cow",
            "--prompt",
            str(prompt_file),
            "--out",
            str(out_file),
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
                    "args": {"commandLine": f"ENV_TAG=1 python3 -B {self.bbx_bin} exec {repo} --prompt {prompt_file}"},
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

        # Trigger one anomaly and verify pure 3-bundle snapshot + observer ro_query!
        self.assertFalse((self.snap_a / "triage-alerter").exists())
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

    def test_4_publish_release_single_pointer_swap_and_v9_rollback(self) -> None:
        env_root = self.tmp / "cutover"
        rel_dir = env_root / "releases"
        plug_dir = env_root / "plugins"
        side_dir = env_root / "sidecars"
        cfg_dir = env_root / "cfg"
        la_dir = env_root / "LaunchAgents"
        v9_snap = rel_dir / ("9" * 40)
        for d in (v9_snap, plug_dir, side_dir / "bbx-retry-attribution", cfg_dir, la_dir):
            d.mkdir(parents=True, exist_ok=True)
        os.symlink(str(v9_snap), plug_dir / "codex-blackbox")
        v9_plist = la_dir / "com.gemini-codex.triage-mailer.plist"
        v9_plist.write_bytes(b"v9-plist-marker")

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
                    "--sidecars-dir",
                    str(side_dir),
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

        self.assertFalse((plug_dir / "codex-blackbox").exists())
        self.assertTrue((side_dir / ".retired-bbx-retry-attribution").is_dir())
        self.assertEqual(os.readlink(rel_dir / "current"), str(rel_dir / sha_2))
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

        # Verify legacy V9 LaunchAgent plist was retired on V10 cutover (V10 runs zero LaunchAgents)!
        self.assertFalse(v9_plist.exists())

        # Roll back V10 -> sha_1 via single pointer swap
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
                "--sidecars-dir",
                str(side_dir),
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

        # Roll back all the way to V9 (--rollback-v9)
        subprocess.run(
            [
                "bash",
                str(pub_script),
                "--rollback-v9",
                "--releases-dir",
                str(rel_dir),
                "--plugins-dir",
                str(plug_dir),
                "--sidecars-dir",
                str(side_dir),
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
        self.assertEqual(os.path.realpath(plug_dir / "codex-blackbox"), str(v9_snap.resolve()))
        self.assertFalse((plug_dir / "bbx-runtime").exists())
        self.assertEqual(v9_plist.read_bytes(), b"v9-plist-marker")
        self.assertTrue((side_dir / "bbx-retry-attribution").is_dir())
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
                "batch-init",
                str(repo),
                "--branch",
                f"feat/{rid}",
                "--goal",
                rid,
                "--run-id",
                rid,
                "--slices",
                json.dumps([{"slice_id": "s1", "spec": {"intent": "x", "scope": {"allowed": ["a/**"]}, "verify_cmd": "true"}}]),
            )
            self.assertEqual(rc, 0)
        ro_script = self.snap_a / "bbx-observer/sidecars/bbx_observer/ro_query.py"
        ro_out = subprocess.check_output([sys.executable, "-B", str(ro_script), "--repo", str(repo)], env=self._env(), text=True)
        run_ids = [row["run_id"] for row in json.loads(ro_out)["runs"]]
        self.assertEqual(run_ids[:2], ["z-new", "a-old"])

        # ISSUE-10 & ISSUE-11:
        # (a) When worker succeeds (SLICE_TARGET) and verify_cmd fails ('false'), PostToolUse is NOT deduplicated away!
        rc, fail_init = self._run_bbx(
            "batch-init",
            str(repo),
            "--branch",
            "feat/vfail",
            "--goal",
            "vfail",
            "--run-id",
            "vfail-run",
            "--slices",
            json.dumps([{"slice_id": "s1", "spec": {"intent": "SLICE_TARGET=a/f.py", "scope": {"allowed": ["a/**"]}, "verify_cmd": "false"}}]),
        )
        self.assertEqual(rc, 0)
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

        # Relative --releases-dir + V9 without initial plist -> rollback-v9 removes V10 plist!
        c2 = self.tmp / "reltest"
        v9_dir = c2 / "v9snap"
        p_dir = c2 / "plugins"
        la_dir = c2 / "la"
        for d in (v9_dir, p_dir, la_dir):
            d.mkdir(parents=True, exist_ok=True)
        os.symlink(str(v9_dir.resolve()), p_dir / "codex-blackbox")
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
                "--sidecars-dir",
                str(c2 / "sc"),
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
        self.assertTrue((c2 / "releases-rel/current/bbx-steward/bin/bbx-steward").is_file())
        self.assertFalse((la_dir / "com.gemini-codex.triage-mailer.plist").exists())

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
                "--sidecars-dir",
                str(c2 / "sc"),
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

        # Rollback-v9 removes V10 plist because V9 had no plist originally (ISSUE-9)!
        subprocess.run(
            [
                "bash",
                str(pub),
                "--rollback-v9",
                "--releases-dir",
                str(c2 / "releases-rel"),
                "--plugins-dir",
                str(p_dir),
                "--sidecars-dir",
                str(c2 / "sc"),
                "--config-dir",
                str(c2 / "cfg"),
                "--launchagents-dir",
                str(la_dir),
                "--skip-launchctl",
            ],
            env=self._env(),
            check=True,
            capture_output=True,
        )
        self.assertFalse((la_dir / "com.gemini-codex.triage-mailer.plist").exists())
        self.assertEqual(os.path.realpath(p_dir / "codex-blackbox"), str(v9_dir.resolve()))

    def test_readonly_steward_atlas_and_observer_end_to_end(self):
        repo = self.tmp / "atlas-e2e-repo"
        repo.mkdir()
        subprocess.run(["git", "init", "-b", "main", str(repo)], check=True, capture_output=True)
        subprocess.run(["git", "-C", str(repo), "config", "user.name", "Smoke"], check=True)
        subprocess.run(["git", "-C", str(repo), "config", "user.email", "smoke@example.com"], check=True)
        (repo / "src/alpha").mkdir(parents=True)
        (repo / "src/beta").mkdir(parents=True)
        (repo / "src/alpha/__init__.py").write_text(
            "from .api import AlphaService\n__all__ = ['AlphaService']\n", encoding="utf-8",
        )
        (repo / "src/alpha/api.py").write_text(
            "class AlphaService:\n    def greet(self, name: str) -> str:\n        return f'hi {name}'\n",
            encoding="utf-8",
        )
        (repo / "src/beta/__init__.py").write_text(
            "from src.alpha import AlphaService\ndef run() -> str:\n    return AlphaService().greet('bbx')\n__all__ = ['run']\n",
            encoding="utf-8",
        )
        subprocess.run(["git", "-C", str(repo), "add", "-A"], check=True)
        subprocess.run(["git", "-C", str(repo), "commit", "-m", "feat: initial modules"], check=True, capture_output=True)

        steward_bin = self.snap_a / "bbx-steward/bin/bbx-steward"
        ro_script = self.snap_a / "bbx-observer/sidecars/bbx_observer/ro_query.py"
        state_dir = self.tmp / "steward-atlas-state"
        env = self._env({"BBX_STEWARD_STATE_DIR": str(state_dir)})

        # 1. Enable from immutable chmod a-w snapshot seeds deterministic Archify v3.3.4 atlas
        en = subprocess.run(
            [sys.executable, "-B", str(steward_bin), "--state-dir", str(state_dir), "enable", str(repo)],
            env=env, capture_output=True, text=True, timeout=60,
        )
        self.assertEqual(en.returncode, 0, en.stderr + en.stdout)
        en_out = json.loads(en.stdout)
        self.assertEqual(en_out["initial_atlas"]["status"], "ok")
        self.assertEqual(en_out["initial_atlas"]["mode"], "deterministic")
        v1 = en_out["initial_atlas"]["version_id"]

        # 2. Observer ro_query reads versioned summary and latest HTML from immutable snapshot
        ro1 = json.loads(subprocess.check_output(
            [sys.executable, "-B", str(ro_script), "--repo", str(repo), "--steward-dir", str(state_dir)],
            env=env, text=True,
        ))
        self.assertIsNotNone(ro1["atlas"])
        self.assertEqual(ro1["atlas"]["version_id"], v1)
        self.assertTrue(ro1["atlas"]["html_available"])
        self.assertFalse(ro1["atlas"]["delta_available"])
        html1 = subprocess.check_output(
            [sys.executable, "-B", str(ro_script), "--repo", str(repo), "--steward-dir", str(state_dir),
             "--atlas-html", "latest", "--version", v1],
            env=env, text=True,
        )
        self.assertIn("<svg", html1)

        # 3. Internal implementation edit does NOT recompile atlas (structural_fingerprint_unchanged)
        (repo / "src/alpha/api.py").write_text(
            "class AlphaService:\n    def greet(self, name: str) -> str:\n        # internal tweak\n        return f'hello {name}'\n",
            encoding="utf-8",
        )
        subprocess.run(["git", "-C", str(repo), "add", "-A"], check=True)
        subprocess.run(["git", "-C", str(repo), "commit", "-m", "refactor: internal body only"], check=True, capture_output=True)
        run_skip = subprocess.run(
            [sys.executable, "-B", str(steward_bin), "--state-dir", str(state_dir), "run-once", "--repo", str(repo), "--no-llm"],
            env=env, capture_output=True, text=True, timeout=60,
        )
        self.assertEqual(run_skip.returncode, 0, run_skip.stderr + run_skip.stdout)
        skip_out = json.loads(run_skip.stdout)
        self.assertEqual(skip_out["repos"][0]["atlas"]["skipped"], "structural_fingerprint_unchanged")

        # 4. Public method signature change produces new version + delta HTML readable by observer
        (repo / "src/alpha/api.py").write_text(
            "class AlphaService:\n    def greet(self, name: str, loud: bool = False) -> str:\n        return name.upper() if loud else name\n",
            encoding="utf-8",
        )
        subprocess.run(["git", "-C", str(repo), "add", "-A"], check=True)
        subprocess.run(["git", "-C", str(repo), "commit", "-m", "feat: extend greet signature"], check=True, capture_output=True)
        upd = subprocess.run(
            [sys.executable, "-B", str(steward_bin), "--state-dir", str(state_dir), "atlas", str(repo), "--no-llm"],
            env=env, capture_output=True, text=True, timeout=60,
        )
        self.assertEqual(upd.returncode, 0, upd.stderr + upd.stdout)
        upd_out = json.loads(upd.stdout)
        v2 = upd_out["atlas"]["version_id"]
        self.assertNotEqual(v2, v1)
        ro2 = json.loads(subprocess.check_output(
            [sys.executable, "-B", str(ro_script), "--repo", str(repo), "--steward-dir", str(state_dir)],
            env=env, text=True,
        ))
        self.assertEqual(ro2["atlas"]["version_id"], v2)
        self.assertTrue(ro2["atlas"]["delta_available"])
        delta_html = subprocess.check_output(
            [sys.executable, "-B", str(ro_script), "--repo", str(repo), "--steward-dir", str(state_dir),
             "--atlas-html", "delta", "--version", v2],
            env=env, text=True,
        )
        self.assertGreater(len(delta_html), 500_000)

        # 5. Disabling the repo hides atlas in observer immediately
        dis = subprocess.run(
            [sys.executable, "-B", str(steward_bin), "--state-dir", str(state_dir), "disable", str(repo)],
            env=env, capture_output=True, text=True, timeout=30,
        )
        self.assertEqual(dis.returncode, 0, dis.stderr + dis.stdout)
        ro3 = json.loads(subprocess.check_output(
            [sys.executable, "-B", str(ro_script), "--repo", str(repo), "--steward-dir", str(state_dir)],
            env=env, text=True,
        ))
        self.assertIsNone(ro3["atlas"])


if __name__ == "__main__":
    unittest.main()
