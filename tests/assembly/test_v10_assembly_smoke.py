"""Tier-2 exported-snapshot assembly smoke tests for BBX V10."""

from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
import fcntl
import json
import os
from pathlib import Path
import plistlib
import socket
import subprocess
import sys
from tempfile import TemporaryDirectory
import textwrap
import threading
import unittest

from assembly.build_release import build_release_snapshot, validate_release_snapshot

REPO_ROOT = Path(__file__).resolve().parents[2]

class _LoopbackListener:
    def __init__(self) -> None:
        self.sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        self.sock.bind(("127.0.0.1", 0))
        self.sock.listen(16)
        self.port = self.sock.getsockname()[1]
        self._stop = False
        self._thread = threading.Thread(target=self._serve, daemon=True)
        self._thread.start()

    def _serve(self) -> None:
        self.sock.settimeout(0.2)
        while not self._stop:
            try:
                conn, _ = self.sock.accept()
                conn.close()
            except OSError:
                continue

    def close(self) -> None:
        self._stop = True
        try:
            self.sock.close()
        except OSError:
            pass
        self._thread.join(timeout=1.0)


def _init_temp_git_repo(path: Path) -> str:
    path.mkdir(parents=True, exist_ok=True)
    subprocess.run(["git", "-C", str(path), "init", "-b", "main"], check=True, capture_output=True)
    subprocess.run(["git", "-C", str(path), "config", "user.name", "Smoke Tester"], check=True)
    subprocess.run(["git", "-C", str(path), "config", "user.email", "smoke@example.com"], check=True)
    (path / "README.md").write_text("# Target Repo\n", encoding="utf-8")
    subprocess.run(["git", "-C", str(path), "add", "README.md"], check=True)
    subprocess.run(["git", "-C", str(path), "commit", "-m", "chore: initial commit"], check=True, capture_output=True)
    return subprocess.check_output(["git", "-C", str(path), "rev-parse", "HEAD"], text=True).strip()


class AssemblySmokeTests(unittest.TestCase):
    def setUp(self) -> None:
        # Short /tmp root so macOS UNIX domain socket path (< 104 bytes) never overflows!
        self._short_tmp = TemporaryDirectory(dir="/tmp", prefix="bbx10-")
        self.tmp = Path(self._short_tmp.name).resolve()
        self.listener = _LoopbackListener()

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

    def test_1_headless_parallel_occ_hooks_and_merge_without_conductor(self) -> None:
        self.assertFalse((self.plugins_dir / "bbx-conductor").exists())
        repo = self.tmp / "biz-repo"
        init_sha = _init_temp_git_repo(repo)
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
        wt_s1 = init_res["run"]["slices"]["s1-mod-a"]["wt_real"]
        lock_msg = f"[SUBAGENT_LOCK role=squad_lead task=s1-mod-a wt={wt_s1} repo={repo}]"
        _, allow_out = self._run_hook(
            "PreToolUse",
            json.dumps({
                "cwd": wt_s1,
                "workspace": str(repo),
                "lastUserInput": lock_msg,
                "toolCall": {
                    "name": "run_command",
                    "args": {"commandLine": f"python3 -B {self.bbx_bin} reverify {repo} {run_id} s1-mod-a"},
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

        # 4. Coordinator invoking bbx merge-main -> force_ask ("decision": "ask")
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
        _init_temp_git_repo(repo)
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

        # Trigger one anomaly and verify exported standalone triage-alerter + observer ro_query!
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

        alerter_bin = self.snap_a / "triage-alerter/alerter.py"
        al_state = self.tmp / "alerter-state"
        al_proc = subprocess.run(
            [sys.executable, "-B", str(alerter_bin), "--run-once", "--state-dir", str(al_state)],
            env=self._env(),
            capture_output=True,
            text=True,
            check=True,
        )
        al_res = json.loads(al_proc.stdout)
        self.assertEqual(al_res["new_tickets"], 1)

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

        sha_1 = "1" * 40
        sha_2 = "2" * 40
        pub_script = REPO_ROOT / "scripts/publish-release.sh"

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
        for b in ("bbx-runtime", "bbx-conductor", "bbx-observer"):
            self.assertEqual(os.readlink(plug_dir / b), str(rel_dir / "current" / b))

        # Verify .pool-launch.lock was released before/after smoke check!
        lock_fd = os.open(cfg_dir / ".pool-launch.lock", os.O_RDWR)
        try:
            fcntl.flock(lock_fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            fcntl.flock(lock_fd, fcntl.LOCK_UN)
        finally:
            os.close(lock_fd)

        # Verify LaunchAgent plist points to releases/current/triage-alerter/alerter.py
        plist_data = plistlib.loads(v9_plist.read_bytes())
        self.assertIn(str(rel_dir / "current" / "triage-alerter" / "alerter.py"), plist_data["ProgramArguments"])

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


if __name__ == "__main__":
    unittest.main()
