"""Stdio tests for the exported BBX MCP bridge."""

import fcntl
import json
import os
from pathlib import Path
import shutil
import signal
from stat import S_IMODE
from tempfile import TemporaryDirectory
import textwrap
from threading import Event
from time import monotonic, sleep
import unittest
from unittest.mock import Mock, patch

from assembly import bbx_mcp
from assembly.build_release import validate_release_snapshot
from boxes.fact_ledger import FactLedger
from contracts.cli_contract import CLI_CONTRACT_VERSION
from contracts.worktree_contract import STATUS_RUNS_LIMIT
from tests.assembly import _assembly_test_base
from tests.assembly.fixtures import init_repo, mcp_session

REPO_ROOT = Path(__file__).resolve().parents[2]
BRIDGE = REPO_ROOT / "assembly" / "bbx_mcp.py"


class BridgeShutdownTests(unittest.TestCase):
    def test_worker_joins_share_one_grace_deadline(self):
        bridge = bbx_mcp._Bridge()
        now = 100.0
        waits = []
        cancellations = [Event(), Event()]

        def join(timeout):
            nonlocal now
            self.assertTrue(all(event.is_set() for event in cancellations))
            waits.append(timeout)
            now += timeout

        for request_id, cancelled in enumerate(cancellations):
            bridge._active[(int, request_id)] = cancelled
            bridge._workers.add(Mock(join=join))
        with patch.object(bbx_mcp, "monotonic", side_effect=lambda: now):
            bridge.finish()
        self.assertEqual(waits, [5, 0])


class StdioMcpTests(unittest.TestCase):
    def setUp(self):
        scratch = TemporaryDirectory(prefix="bbx-mcp-")
        self.addCleanup(scratch.cleanup)
        self.root = Path(scratch.name).resolve()
        self.env = {**os.environ, "BBX_TEST_MARKERS": str(self.root)}
        self.releases = self.root / "custom-releases"

    def fake_runtime(self, tag, *, version=CLI_CONTRACT_VERSION):
        root = self.releases / (tag * 40) / "bbx-runtime"
        target = root / "bin" / "bbx"
        target.parent.mkdir(parents=True)
        (root / "contracts").mkdir()
        (root / "contracts" / "cli_contract.py").write_text(f"CLI_CONTRACT_VERSION = {version!r}\n", encoding="utf-8")
        target.write_text(
            '''import json
import os
from pathlib import Path
import shutil
import signal
import subprocess
import sys
import time

argv = sys.argv[1:]
prompt = next((arg.removeprefix("--prompt-text=") for arg in argv if arg.startswith("--prompt-text=")), "")
markers = Path(os.environ["BBX_TEST_MARKERS"])
if prompt.startswith("long"):
    if prompt.startswith("long-stubborn"):
        signal.signal(signal.SIGTERM, signal.SIG_IGN)
    subprocess.Popen([sys.executable, "-B", "-c", """
import fcntl, os, signal, sys, time
signal.signal(signal.SIGTERM, signal.SIG_IGN)
with open(sys.argv[1], 'w') as marker:
    fcntl.flock(marker, fcntl.LOCK_EX)
    marker.write(str(os.getpid()))
    marker.flush()
    time.sleep(60)
""", str(markers / f"{prompt}.grandchild")])
if prompt.startswith(("hold-", "long")):
    (markers / f"{prompt}.pid").write_text(str(os.getpid()))
    release = markers / f"{prompt}.release"
    deadline = time.monotonic() + 60
    while time.monotonic() < deadline and not release.exists():
        time.sleep(0.02)
if "--prompt-text=huge" in argv:
    sys.stdout.write("x" * 1_200_000)
    sys.stderr.write("y" * 1_200_000)
    sys.exit(19)
stdin = sys.stdin.read()
print(json.dumps({"ok": "--stats" not in argv, "argv": argv, "stdin": stdin, "snapshot": __file__}))
sys.exit(7 if "--stats" in argv else 0)
''', encoding="utf-8",
        )
        return target

    def use_snapshot(self, target):
        next_link = self.releases / "next"
        next_link.symlink_to(target.parents[2], target_is_directory=True)
        next_link.replace(self.releases / "current")

    def wait_for_pid(self, filename):
        marker = self.root / filename
        deadline = monotonic() + 4
        while monotonic() < deadline:
            try:
                pid = int(marker.read_text(encoding="utf-8"))
            except (FileNotFoundError, ValueError):
                sleep(0.02)
                continue
            self.addCleanup(self.kill_if_running, pid)
            return pid
        self.fail(f"The runtime did not write {filename}")

    def wait_for_processes(self, prompt):
        pid = self.wait_for_pid(f"{prompt}.pid")
        self.wait_for_pid(f"{prompt}.grandchild")
        return pid

    @staticmethod
    def kill_if_running(pid):
        try:
            os.kill(pid, signal.SIGKILL)
        except ProcessLookupError:
            pass

    def assert_processes_stopped(self, pid, prompt):
        with self.assertRaises(ProcessLookupError):
            os.kill(pid, 0)
        # The exit releases the lock even if the grandchild still awaits reaping.
        deadline = monotonic() + 1
        with (self.root / f"{prompt}.grandchild").open() as marker:
            while True:
                try:
                    fcntl.flock(marker, fcntl.LOCK_EX | fcntl.LOCK_NB)
                    return
                except BlockingIOError:
                    if monotonic() >= deadline:
                        self.fail("The grandchild is still running")
                    sleep(0.02)

    def test_handshake_and_zero_escaping_argv_with_large_stdin(self):
        target = self.fake_runtime("a")
        env = {**self.env, "BBX_RUNTIME_BIN": str(target)}
        with mcp_session(BRIDGE, env) as session:
            session.send("initialize", request_id=1, protocolVersion="2024-11-05")
            session.send("notifications/initialized")
            session.send("tools/list", request_id=2)
            hello = session.receive()
            self.assertEqual(hello["result"], {
                "protocolVersion": "2024-11-05", "capabilities": {"tools": {}},
                "serverInfo": {"name": "bbx", "version": CLI_CONTRACT_VERSION},
            })
            listed = session.receive()
            self.assertEqual(listed["id"], 2)
            self.assertEqual(len(listed["result"]["tools"]), 10)
            self.assertEqual({tool["name"] for tool in listed["result"]["tools"]}, {
                "bbx_branch", "bbx_work", "bbx_review", "bbx_exec", "bbx_merge_main", "bbx_status",
                "bbx_run", "bbx_land_batch", "bbx_update_spec", "bbx_reverify",
            })
            repo = str(self.root / "repo 'with quotes'")
            prompt = '- "double" and \'single\'\n$HOME & *) \\'
            session.call("bbx_exec", 3, repo=repo, prompt_text=prompt)
            result = session.receive()["result"]
            self.assertFalse(result["isError"])
            text = result["content"][0]["text"]
            expected = {"ok": True, "argv": ["exec", f"--prompt-text={prompt}", "--", repo],
                        "stdin": "", "snapshot": str(target)}
            self.assertEqual(text, json.dumps(expected) + "\n")

            large = "中" * 70_000
            session.call("bbx_exec", 4, repo=repo, prompt_text=large, sandbox="cow")
            response = session.receive()
            self.assertEqual(response["id"], 4)
            self.assertEqual(json.loads(response["result"]["content"][0]["text"]), {
                **expected, "argv": ["exec", "--prompt-text=-", "--sandbox=cow", "--", repo], "stdin": large,
            })
            session.call("bbx_status", 5, stats=True)
            result = session.receive()["result"]
            self.assertTrue(result["isError"])
            self.assertEqual(json.loads(result["content"][0]["text"])["exit_code"], 7)

    def test_branch_work_and_review_convert_minimal_calls(self):
        target = self.fake_runtime("a")
        repo = str(self.root)
        plan = str(self.root / "plan 'quoted'.md")
        args = {"repo": repo, "branch": "feat/delivery"}
        with mcp_session(BRIDGE, {**self.env, "BBX_RUNTIME_BIN": str(target)}) as session:
            for subcommand, extra, options in (
                ("branch", {"plan": plan, "gate": "make check", "reset": True},
                 [f"--plan={plan}", "--gate=make check", "--reset"]),
                ("work", {"verify_cmd": "true"}, ["--verify-cmd=true"]),
                ("review", {}, []),
            ):
                session.call("bbx_" + subcommand, **args, **extra)
                result = session.receive()["result"]
                self.assertFalse(result["isError"], result)
                receipt = json.loads(result["content"][0]["text"])
                self.assertEqual(receipt["argv"], [subcommand, "--branch=feat/delivery", *options, "--", repo])
                self.assertEqual(receipt["stdin"], "")

    def test_work_forwards_batch_protect_with_slices(self):
        target = self.fake_runtime("a")
        slices = [
            {"slice_id": "flat", "intent": "A", "scope": {"allowed": ["a/**"]}},
            {"slice_id": "inherited", "scope": {"allowed": ["b/**"]}},
        ]
        protect = ["README.md", "docs/**"]
        with mcp_session(BRIDGE, {**self.env, "BBX_RUNTIME_BIN": str(target)}) as session:
            session.call("bbx_work", repo=str(self.root), branch="feat/batch", slices=slices, protect=protect)
            result = session.receive()["result"]
            self.assertFalse(result["isError"], result)
            payload = json.loads(result["content"][0]["text"])
            options = dict(arg.split("=", 1) for arg in payload["argv"] if arg.startswith("--") and "=" in arg)
            self.assertEqual(json.loads(options["--slices"]), slices)
            self.assertEqual(json.loads(options["--protect"]), protect)

    def test_overlapping_calls_succeed_with_distinct_typed_ids(self):
        target = self.fake_runtime("a")
        calls = [(1, "hold-int"), (1.0, "hold-float"), ("1", "hold-string")]
        with mcp_session(BRIDGE, {**self.env, "BBX_RUNTIME_BIN": str(target)}) as session:
            for request_id, prompt in calls:
                session.call("bbx_exec", request_id, repo=str(self.root), prompt_text=prompt)
            for _, prompt in calls:
                self.wait_for_pid(f"{prompt}.pid")
            for _, prompt in calls:
                (self.root / f"{prompt}.release").touch()

            pending = {(type(request_id), request_id): prompt for request_id, prompt in calls}
            for _ in calls:
                response = session.receive()
                request_id = response["id"]
                prompt = pending.pop((type(request_id), request_id))
                self.assertFalse(response["result"]["isError"])
                payload = json.loads(response["result"]["content"][0]["text"])
                self.assertIn(f"--prompt-text={prompt}", payload["argv"])

    def test_duplicate_active_id_is_rejected_and_can_be_reused(self):
        target = self.fake_runtime("a")
        with mcp_session(BRIDGE, {**self.env, "BBX_RUNTIME_BIN": str(target)}) as session:
            session.call("bbx_exec", "same", repo=str(self.root), prompt_text="hold-original")
            self.wait_for_pid("hold-original.pid")

            session.call("bbx_status", "same")
            duplicate = session.receive(timeout=2)
            self.assertEqual(duplicate["id"], "same")
            self.assertTrue(duplicate["result"]["isError"])
            self.assertIn("already active", duplicate["result"]["content"][0]["text"])

            (self.root / "hold-original.release").touch()
            original = session.receive()
            self.assertEqual(original["id"], "same")
            self.assertFalse(original["result"]["isError"])
            self.assertIn("--prompt-text=hold-original", original["result"]["content"][0]["text"])
            session.call("bbx_status", "same")
            reused = session.receive()
            self.assertEqual(reused["id"], "same")
            self.assertFalse(reused["result"]["isError"])

    def test_ping_and_targeted_cancellation_during_overlapping_calls(self):
        target = self.fake_runtime("a")
        env = {**self.env, "BBX_RUNTIME_BIN": str(target)}
        with mcp_session(BRIDGE, env) as session:
            session.call("bbx_exec", 1, repo=str(self.root), prompt_text="hold-other")
            session.call("bbx_exec", 1.0, repo=str(self.root), prompt_text="long")
            self.wait_for_pid("hold-other.pid")
            pid = self.wait_for_processes("long")
            session.send("notifications/cancelled", requestId=[])
            session.send("notifications/cancelled", requestId="different")
            session.send("tools/list", request_id="list")
            self.assertEqual(session.receive(timeout=2)["id"], "list")
            session.send("ping", request_id="ping")
            self.assertEqual(session.receive(timeout=2), {"jsonrpc": "2.0", "id": "ping", "result": {}})
            session.send("notifications/cancelled", requestId=1.0)
            done = session.receive(timeout=5)
            self.assertIs(type(done["id"]), float)
            self.assertEqual(done["id"], 1.0)
            self.assertTrue(done["result"]["isError"])
            self.assertIn("cancelled", done["result"]["content"][0]["text"])
            self.assert_processes_stopped(pid, "long")
            (self.root / "hold-other.release").touch()
            other = session.receive()
            self.assertIs(type(other["id"]), int)
            self.assertEqual(other["id"], 1)
            self.assertFalse(other["result"]["isError"])

    def test_stdin_eof_cancels_all_active_calls_and_terminates_process_groups(self):
        target = self.fake_runtime("a")
        calls = {1: "long-stubborn-one", 2: "long-stubborn-two"}
        with mcp_session(BRIDGE, {**self.env, "BBX_RUNTIME_BIN": str(target)}) as session:
            for request_id, prompt in calls.items():
                session.call("bbx_exec", request_id, repo=str(self.root), prompt_text=prompt)
            pids = {prompt: self.wait_for_processes(prompt) for prompt in calls.values()}
            session.proc.stdin.close()
            self.assertEqual(session.proc.wait(timeout=5), 0)
            for _ in range(len(calls)):
                response = session.receive(timeout=1)
                self.assertTrue(response["result"]["isError"])
                self.assertIn("cancelled", response["result"]["content"][0]["text"])
                prompt = calls.pop(response["id"])
                self.assert_processes_stopped(pids[prompt], prompt)

    def test_expired_call_terminates_child_and_releases_slot(self):
        target = self.fake_runtime("a")
        expire = self.root / "expire"
        entry = self.root / "short_timeout.py"
        entry.write_text(
            f"import sys\nsys.path.insert(0, {str(REPO_ROOT)!r})\n"
            "from pathlib import Path\n"
            "from time import monotonic\n"
            "from assembly import bbx_mcp\n"
            f"expire = Path({str(expire)!r})\n"
            "bbx_mcp.monotonic = lambda: monotonic() + (bbx_mcp._TIMEOUT_SECONDS if expire.exists() else 0)\n"
            "raise SystemExit(bbx_mcp.main())\n",
            encoding="utf-8",
        )
        with mcp_session(entry, {**self.env, "BBX_RUNTIME_BIN": str(target)}) as session:
            session.call("bbx_exec", repo=str(self.root), prompt_text="long")
            pid = self.wait_for_processes("long")
            expire.touch()
            result = session.receive(timeout=6)["result"]
            self.assertTrue(result["isError"])
            self.assertIn("timed out", result["content"][0]["text"])
            self.assert_processes_stopped(pid, "long")
            session.call("bbx_status", 2)
            self.assertFalse(session.receive()["result"]["isError"])

    def test_batch_frames_follow_negotiated_protocol(self):
        target = self.fake_runtime("a")
        notification = {"jsonrpc": "2.0", "method": "notifications/initialized"}
        ping = {"jsonrpc": "2.0", "id": 2, "method": "ping"}
        listing = {"jsonrpc": "2.0", "id": 3, "method": "tools/list"}
        with mcp_session(BRIDGE, {**self.env, "BBX_RUNTIME_BIN": str(target)}) as session:
            def send_batch(items):
                session.proc.stdin.write(json.dumps(items) + "\n")
                session.proc.stdin.flush()

            session.send("initialize", request_id=1, protocolVersion="2025-03-26")
            self.assertEqual(session.receive()["result"]["protocolVersion"], "2025-03-26")
            send_batch([notification, ping, listing])
            pong, tools = session.receive()
            self.assertEqual(pong, {"jsonrpc": "2.0", "id": 2, "result": {}})
            self.assertEqual(tools["id"], 3)
            self.assertIn("bbx_status", {tool["name"] for tool in tools["result"]["tools"]})
            send_batch([notification])
            send_batch([])
            self.assertEqual(session.receive()["error"]["code"], -32600)

            call = {"jsonrpc": "2.0", "id": 4, "method": "tools/call", "params": {"name": "bbx_status"}}
            send_batch([ping, call, False])
            pong, status, invalid = session.receive()
            self.assertEqual(pong["id"], 2)
            self.assertEqual(status["id"], 4)
            self.assertFalse(status["result"]["isError"])
            self.assertIsNone(invalid["id"])
            self.assertEqual(invalid["error"]["code"], -32600)

            session.send("initialize", request_id=5, protocolVersion="2025-11-25")
            self.assertEqual(session.receive()["result"]["protocolVersion"], "2025-11-25")
            send_batch([ping, listing])
            self.assertEqual(session.receive()["error"]["code"], -32600)

    def test_source_checkout_falls_back_to_cli_without_a_snapshot(self):
        home = self.root / "home"
        home.mkdir()
        env = {"PATH": os.environ.get("PATH", os.defpath), "HOME": str(home)}
        with mcp_session(BRIDGE, env) as session:
            session.call("bbx_status")
            result = session.receive()["result"]
            self.assertFalse(result["isError"], result)
            status = json.loads(result["content"][0]["text"])
            self.assertIs(status["ok"], True)
            self.assertEqual(status["contract_version"], CLI_CONTRACT_VERSION)

    def test_repository_status_returns_large_history_as_complete_mcp_json(self):
        home = self.root / "home"
        home.mkdir()
        repo = self.root / "repo"
        base = init_repo(repo)
        target = "refs/heads/feat/history"
        run_dir = repo / ".git" / "bbx" / "runs"
        merge_dir = repo / ".git" / "bbx" / "merges"
        run_dir.mkdir(parents=True)
        merge_dir.mkdir()
        count = STATUS_RUNS_LIMIT + 2
        spec = {"intent": "Implement the planned change. " * 2_000}
        dispositions = {f"slice-{index}": "engine_landed" for index in range(2_000)}
        for index in range(count):
            run_id = f"batch-{index}"
            verified = f"{index + 1:040x}"
            run = {
                "run_id": run_id, "target_ref": target, "base_sha": base, "child_wt": str(repo),
                "instance_id": "old", "goal": "History", "planned_slices": ["one"],
                "slices": {"one": {"spec": spec, "staged_oid": verified}}, "manifest": {"one": spec},
                "landed": {"landed_oid": verified}, "merged_verified_sha": verified,
            }
            merge = {"verified_sha": verified, "target_ref": target, "main_after": verified,
                     "run_ids": [run_id], "slice_dispositions": {run_id: dispositions}}
            (run_dir / f"{run_id}.json").write_text(json.dumps(run), encoding="utf-8")
            (merge_dir / f"{verified}.json").write_text(json.dumps(merge), encoding="utf-8")

        env = {"PATH": os.environ.get("PATH", os.defpath), "HOME": str(home)}
        with mcp_session(BRIDGE, env) as session:
            session.call("bbx_status", repo=str(repo))
            result = session.receive()["result"]
        self.assertFalse(result["isError"], result)
        status = json.loads(result["content"][0]["text"])
        self.assertFalse(status.get("truncated", False))
        self.assertEqual((status["total_runs"], status["total_merges"]), (count, count))
        self.assertEqual((len(status["runs"]), len(status["merges"])), (STATUS_RUNS_LIMIT, STATUS_RUNS_LIMIT))
        self.assertTrue(all({"manifest", "slices"}.isdisjoint(run) for run in status["runs"]))
        self.assertTrue(all("slice_dispositions" not in merge for merge in status["merges"]))

    def test_hot_swap_checks_new_contract_and_recovers_after_rollback(self):
        env = self.env.copy()
        env.pop("BBX_RUNTIME_BIN", None)
        initial = self.fake_runtime("a")
        incompatible = self.fake_runtime("b", version="different")
        compatible = self.fake_runtime("c")
        self.use_snapshot(initial)
        entry = initial.parents[1] / "assembly" / "bbx_mcp.py"
        entry.parent.mkdir()
        entry.write_bytes(BRIDGE.read_bytes())
        for package in ("vocab", "contracts"):
            shutil.copytree(
                REPO_ROOT / package,
                initial.parents[1] / package,
                dirs_exist_ok=True,
                ignore=shutil.ignore_patterns("__pycache__", "*.pyc"),
            )
        with mcp_session(entry, env) as session:
            for index, target in enumerate((initial, incompatible, compatible, initial), 1):
                self.use_snapshot(target)
                session.call("bbx_status", index)
                result = session.receive()["result"]
                text = result["content"][0]["text"]
                if target == incompatible:
                    self.assertTrue(result["isError"])
                    self.assertIn("contract version changed", text)
                    self.assertIn("Reconnect MCP", text)
                else:
                    self.assertFalse(result["isError"])
                    self.assertEqual(json.loads(text)["snapshot"], str(target))
            (self.releases / "current").unlink()
            session.call("bbx_status", 5)
            self.assertTrue(session.receive()["result"]["isError"])

    def test_output_capture_is_bounded_for_both_streams(self):
        target = self.fake_runtime("a")
        env = {**self.env, "BBX_RUNTIME_BIN": str(target)}
        with mcp_session(BRIDGE, env) as session:
            session.call("bbx_exec", repo=str(self.root), prompt_text="huge")
            result = session.receive()["result"]
            self.assertTrue(result["isError"])
            failure = json.loads(result["content"][0]["text"])
            captured, notice = failure["output"].splitlines()
            self.assertEqual(failure["exit_code"], 19)
            self.assertEqual(len(captured), 1_048_576)
            self.assertIn("stdout truncated", notice)
        captured, notice = "".join(session.diagnostics).splitlines()
        self.assertEqual(len(captured), 1_048_576)
        self.assertIn("stderr truncated", notice)


class ExportedMcpTests(_assembly_test_base.AssemblyTestBase):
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
