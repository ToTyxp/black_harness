"""Stdio protocol and subprocess lifecycle tests for the BBX MCP bridge."""

import fcntl
import json
import os
from pathlib import Path
import shutil
import signal
from tempfile import TemporaryDirectory
from threading import Event
from time import monotonic, sleep
import unittest
from unittest.mock import Mock, patch

from assembly import bbx_mcp
from contracts.cli.cli_contract import CLI_CONTRACT_VERSION
from contracts.ports.worktree_contract import STATUS_RUNS_LIMIT
from tests.assembly._assembly_test_base import REPO_ROOT
from tests.assembly.fixtures import init_repo, mcp_session


BRIDGE = REPO_ROOT / "assembly" / "bbx_mcp.py"
CHILD_CLEANUP_TIMEOUT_SEC = bbx_mcp.MCP_CHILD_TERM_GRACE_SEC + 2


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
        self.assertEqual(waits, [bbx_mcp.MCP_SHUTDOWN_GRACE_SEC, 0])


class StdioMcpTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        scratch = cls.enterClassContext(TemporaryDirectory(prefix="bbx-mcp-runtime-"))
        cls.default_runtime = cls.fake_runtime(Path(scratch).resolve(), "a")

    def setUp(self):
        scratch = TemporaryDirectory(prefix="bbx-mcp-")
        self.addCleanup(scratch.cleanup)
        self.root = Path(scratch.name).resolve()
        self.env = {**os.environ, "BBX_TEST_MARKERS": str(self.root)}
        self.releases = self.root / "custom-releases"
        self.runtime_env = {**self.env, "BBX_RUNTIME_BIN": str(self.default_runtime)}

    @staticmethod
    def fake_runtime(releases, tag, *, version=CLI_CONTRACT_VERSION):
        root = releases / (tag * 40) / "bbx-runtime"
        target = root / "bin" / "bbx"
        target.parent.mkdir(parents=True)
        (root / "contracts" / "cli").mkdir(parents=True)
        (root / "contracts" / "cli" / "cli_contract.py").write_text(f"CLI_CONTRACT_VERSION = {version!r}\n", encoding="utf-8")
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
receipt = markers / "receipt.json"
if receipt.exists():
    sys.stdout.buffer.write(receipt.read_bytes())
    sys.exit(7 if "--stats" in argv else 0)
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

    def test_handshake_and_cli_forwarding(self):
        with mcp_session(BRIDGE, self.runtime_env) as session:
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
            self.assertEqual(len(listed["result"]["tools"]), 14)
            self.assertEqual({tool["name"] for tool in listed["result"]["tools"]}, {
                "bbx_branch", "bbx_delegate", "bbx_submit", "bbx_wait", "bbx_abort", "bbx_review", "bbx_exec", "bbx_merge_main", "bbx_status",
                "bbx_merge_branch", "bbx_run", "bbx_land_batch", "bbx_update_spec", "bbx_reverify",
            })
            repo = str(self.root / "repo 'with quotes'")
            prompt = '- "double" and \'single\'\n$HOME & *) \\'
            session.call("bbx_exec", 3, repo=repo, prompt_text=prompt)
            result = session.receive()["result"]
            self.assertFalse(result["isError"])
            text = result["content"][0]["text"]
            expected = {"ok": True, "argv": ["exec", f"--prompt-text={prompt}", "--", repo],
                        "stdin": "", "snapshot": str(self.default_runtime)}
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

            plan = str(self.root / "plan 'quoted'.md")
            gate = "make check"
            session.call("bbx_branch", 6, repo=repo, branch="feat/delivery--child", base="feat/delivery",
                         plan=plan, gate=gate, reset=True)
            response = session.receive()
            self.assertEqual(response["id"], 6)
            result = response["result"]
            self.assertFalse(result["isError"], result)
            self.assertEqual(json.loads(result["content"][0]["text"])["argv"], [
                "branch", "--branch=feat/delivery--child", "--base=feat/delivery", f"--plan={plan}", f"--gate={gate}",
                "--reset", "--", repo,
            ])

            slices = [
                {"slice_id": "flat", "intent": "A", "scope": {"allowed": ["a/**"]}},
                {"slice_id": "inherited", "scope": {"allowed": ["b/**"]}},
            ]
            protect = ["README.md", "docs/**"]
            session.call("bbx_submit", 7, repo=repo, branch="feat/batch", request_id="req-7",
                         slices=slices, protect=protect)
            result = session.receive()["result"]
            self.assertFalse(result["isError"], result)
            payload = json.loads(result["content"][0]["text"])
            options = dict(arg.split("=", 1) for arg in payload["argv"] if arg.startswith("--") and "=" in arg)
            self.assertEqual(options["--request-id"], "req-7")
            self.assertEqual(json.loads(options["--slices"]), slices)
            self.assertEqual(json.loads(options["--protect"]), protect)

            verified = "a" * 40
            session.call("bbx_merge_branch", 8, repo=repo, branch="feat/delivery--child", verified_sha=verified,
                         cleanup=True)
            result = session.receive()["result"]
            self.assertFalse(result["isError"], result)
            self.assertEqual(json.loads(result["content"][0]["text"])["argv"], [
                "merge-branch", "--cleanup", "--", repo, "feat/delivery--child", verified,
            ])

    def test_overlapping_calls_succeed_with_distinct_typed_ids(self):
        calls = [(1, "hold-int"), (1.0, "hold-float"), ("1", "hold-string")]
        with mcp_session(BRIDGE, self.runtime_env) as session:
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
        with mcp_session(BRIDGE, self.runtime_env) as session:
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
        with mcp_session(BRIDGE, self.runtime_env) as session:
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
            done = session.receive(timeout=CHILD_CLEANUP_TIMEOUT_SEC)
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
        calls = {1: "long-stubborn-one", 2: "long-stubborn-two"}
        with mcp_session(BRIDGE, self.runtime_env) as session:
            for request_id, prompt in calls.items():
                session.call("bbx_exec", request_id, repo=str(self.root), prompt_text=prompt)
            pids = {prompt: self.wait_for_processes(prompt) for prompt in calls.values()}
            session.proc.stdin.close()
            self.assertEqual(session.proc.wait(timeout=bbx_mcp.MCP_SHUTDOWN_GRACE_SEC + 2), 0)
            for _ in range(len(calls)):
                response = session.receive(timeout=1)
                self.assertTrue(response["result"]["isError"])
                self.assertIn("cancelled", response["result"]["content"][0]["text"])
                prompt = calls.pop(response["id"])
                self.assert_processes_stopped(pids[prompt], prompt)

    def test_expired_call_terminates_child_and_releases_slot(self):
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
        with mcp_session(entry, self.runtime_env) as session:
            session.call("bbx_exec", repo=str(self.root), prompt_text="long")
            pid = self.wait_for_processes("long")
            expire.touch()
            result = session.receive(timeout=CHILD_CLEANUP_TIMEOUT_SEC)["result"]
            self.assertTrue(result["isError"])
            self.assertIn("timed out", result["content"][0]["text"])
            self.assert_processes_stopped(pid, "long")
            session.call("bbx_status", 2)
            self.assertFalse(session.receive()["result"]["isError"])

    def test_strict_frames_reject_before_dispatch_and_keep_serving(self):
        env = {**self.runtime_env, "BBX_LOG_DIR": str(self.root / "logs")}
        with mcp_session(BRIDGE, env) as session:
            for args, code in (('{"pool":true,"pool":false}', "DUPLICATE_KEY"),
                               ('{"pool":1e999}', "INVALID_JSON"), ('{"pool":NaN}', "INVALID_JSON")):
                session.proc.stdin.write('{"jsonrpc":"2.0","id":3,"method":"tools/call",'
                                         '"params":{"name":"bbx_status","arguments":' + args + '}}\n')
                session.proc.stdin.flush()
                response = session.receive()
                self.assertIsNone(response["id"])
                self.assertEqual(response["error"]["code"], -32700)
                self.assertIn(code, response["error"]["message"])
            session.send("ping", request_id=4)
            self.assertEqual(session.receive()["result"], {})

    def test_wait_and_abort_forward_binding_and_timeout(self):
        with mcp_session(BRIDGE, self.runtime_env) as session:
            for name, arguments, flags in (
                ("wait", {"lease_ids": ["l1"], "timeout_sec": 1.5}, ['--lease-ids=["l1"]', "--timeout-sec=1.5"]),
                ("abort", {"lease_id": "l1", "reason": "stop now"}, ["--lease-id=l1", "--reason=stop now"]),
            ):
                session.call("bbx_" + name, repo=str(self.root), branch="feat/batch", **arguments)
                result = session.receive()["result"]
                self.assertFalse(result["isError"], result)
                self.assertEqual(json.loads(result["content"][0]["text"])["argv"],
                                 [name, "--branch=feat/batch", *flags, "--", str(self.root)])

    def test_batch_frames_follow_negotiated_protocol(self):
        notification = {"jsonrpc": "2.0", "method": "notifications/initialized"}
        ping = {"jsonrpc": "2.0", "id": 2, "method": "ping"}
        listing = {"jsonrpc": "2.0", "id": 3, "method": "tools/list"}
        with mcp_session(BRIDGE, self.runtime_env) as session:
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
        if "TMPDIR" in os.environ:
            env["TMPDIR"] = os.environ["TMPDIR"]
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
        if "TMPDIR" in os.environ:
            env["TMPDIR"] = os.environ["TMPDIR"]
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
        for bridge, runtime in (("11.1", "12.0"), ("12.0", "11.1")):
            with self.subTest(bridge=bridge, runtime=runtime):
                self._check_hot_swap(bridge, runtime)

    def _check_hot_swap(self, bridge, runtime):
        env = self.env.copy()
        env.pop("BBX_RUNTIME_BIN", None)
        self.releases = self.root / bridge
        initial = self.fake_runtime(self.releases, "a", version=bridge)
        incompatible = self.fake_runtime(self.releases, "b", version=runtime)
        compatible = self.fake_runtime(self.releases, "c", version=bridge)
        self.use_snapshot(initial)
        entry = initial.parents[1] / "assembly" / "bbx_mcp.py"
        entry.parent.mkdir()
        entry.write_bytes(BRIDGE.read_bytes())
        shutil.copy2(REPO_ROOT / "model-policy.json", initial.parents[1])
        shutil.copy2(REPO_ROOT / "guard-policy.json", initial.parents[1])
        for package in ("vocab", "contracts"):
            shutil.copytree(
                REPO_ROOT / package,
                initial.parents[1] / package,
                dirs_exist_ok=True,
                ignore=shutil.ignore_patterns("__pycache__", "*.pyc"),
            )
        contract = initial.parents[1] / "contracts" / "cli" / "cli_contract.py"
        contract.write_text(contract.read_text(encoding="utf-8").replace(
            f'CLI_CONTRACT_VERSION = "{CLI_CONTRACT_VERSION}"', f'CLI_CONTRACT_VERSION = "{bridge}"',
        ), encoding="utf-8")
        with mcp_session(entry, env) as session:
            for index, target in enumerate((initial, incompatible, compatible, initial), 1):
                self.use_snapshot(target)
                session.call("bbx_status", index)
                result = session.receive()["result"]
                text = result["content"][0]["text"]
                if target == incompatible:
                    self.assertTrue(result["isError"])
                    self.assertIn(f"contract version changed (bridge {bridge}, runtime {runtime})", text)
                    self.assertIn("Reconnect MCP", text)
                else:
                    self.assertFalse(result["isError"])
                    self.assertEqual(json.loads(text)["snapshot"], str(target))
            (self.releases / "current").unlink()
            session.call("bbx_status", 5)
            self.assertTrue(session.receive()["result"]["isError"])

    def test_invalid_receipts_fail_closed(self):
        with mcp_session(BRIDGE, self.runtime_env) as session:
            for size in (0, 1_300_000):
                prefix = '{"ok":true,"details":"' + "x" * size + '"'
                for suffix in (',"ok":true}', ',"ignored":[NaN]}', ',"ignored":1e999}',
                               ',"ignored":{"x":1,"x":2}}', '}garbage', ',}'):
                    with self.subTest(size=size, suffix=suffix):
                        (self.root / "receipt.json").write_text(prefix + suffix)
                        session.call("bbx_status", repo=str(self.root))
                        result = session.receive()["result"]
                        self.assertTrue(result["isError"])
                        data = json.loads(result["content"][0]["text"])
                        self.assertFalse(data["ok"])
                        self.assertTrue(data["evidence_incomplete"])
            for raw in (b"[]", b"null", b'{"ok":true,"bad":"\xff"}', b""):
                (self.root / "receipt.json").write_bytes(raw)
                for code in (0, 7):
                    with self.subTest(raw=raw, code=code):
                        session.call("bbx_status", repo=str(self.root), stats=bool(code))
                        result = session.receive()["result"]
                        self.assertTrue(result["isError"])
                        data = json.loads(result["content"][0]["text"])
                        self.assertIs(data["ok"], False)
                        self.assertIs(data["evidence_incomplete"], True)
                        self.assertEqual(data["exit_code"], code)
                        self.assertNotIn("bad", data)

    def test_oversized_receipts_preserve_command_evidence(self):
        branch = {"branch": "feat/batch"}
        sha = "a" * 40
        request_id = "req-" + "x" * bbx_mcp._METADATA_VALUE_BYTES
        identities = [
            {"lease_id": f"lease-{i}", "run_id": "run", "slice_id": str(i), "state": "ACTIVE", "generation": i}
            for i in range(100)
        ]
        cases = [
            ("review", branch, {"verdict": "ISSUES_FOUND", "intent_aligned": False, "reviewed_sha": sha,
                                "out_path": "/report", "review_mode": "incremental", "round": 2}),
            ("submit", {**branch, "request_id": request_id},
             {"tickets": identities, "lease_index_warning": "readonly", "replayed": True, "request_id": request_id}),
            ("merge_branch", {**branch, "verified_sha": sha}, {"verified_sha": sha, "main_after": "b" * 40}),
            ("exec", {"prompt_text": "inspect"}, {"repo_head_sha": None, "head_drifted": True, "out": "/log"}),
            ("wait", branch, {"state": "LANDED", "landed_oid": sha}),
        ]
        with mcp_session(BRIDGE, self.runtime_env) as session:
            for index, (command, arguments, expected) in enumerate(cases):
                with self.subTest(command=command):
                    expected.update(instance_id="instance", contract_version=CLI_CONTRACT_VERSION)
                    receipt = {"ok": True, "details": {"state": "nested", "text": "x" * 1_100_000}, **expected}
                    if command == "submit":
                        receipt["tickets"] = [{"binding": {"state": "nested", "text": "}" * 12000}, **ticket}
                                              for ticket in identities]
                    (self.root / "receipt.json").write_text(json.dumps(receipt))
                    session.call("bbx_" + command, index + 1, repo=str(self.root), **arguments)
                    result = session.receive()["result"]
                    text = result["content"][0]["text"]
                    self.assertLessEqual(len(text.encode()), bbx_mcp._OUTPUT_LIMIT)
                    data = json.loads(text)
                    self.assertTrue(data["truncated"])
                    self.assertEqual({key: data[key] for key in expected}, expected)
                    self.assertEqual(result["isError"], command == "review")
                    self.assertEqual(data["ok"], command != "review")
                    self.assertEqual(data.get("evidence_incomplete", False), command == "review")

    def test_small_tickets_stay_intact_and_missing_request_id_comes_from_submit(self):
        request_id = '重放"\\' * 2048
        tickets = [{"lease_id": "lease", "binding": {"state": "nested"}}]
        receipt = {"details": "x" * 1_100_000, "tickets": tickets, "ok": True}
        (self.root / "receipt.json").write_text(json.dumps(receipt))
        with mcp_session(BRIDGE, self.runtime_env) as session:
            session.call("bbx_submit", repo=str(self.root), branch="feat/batch", request_id=request_id)
            result = session.receive()["result"]
        self.assertFalse(result["isError"])
        text = result["content"][0]["text"]
        self.assertLessEqual(len(text.encode()), bbx_mcp._OUTPUT_LIMIT)
        data = json.loads(text)
        self.assertTrue(data["truncated"])
        self.assertFalse(data.get("evidence_incomplete", False))
        self.assertEqual(data["tickets"], tickets)
        self.assertEqual(data["request_id"], request_id)

    def test_ticket_identity_overflow_keeps_replay_key_and_fails_closed(self):
        request_id = "retry-" + "x" * bbx_mcp._METADATA_VALUE_BYTES
        ticket = {"run_id": "run", "slice_id": "x" * 6000, "generation": 1, "state": "ACTIVE"}
        tickets = [{**ticket, "lease_id": str(i)} for i in range(180)]
        receipt = {"tickets": tickets, "ok": True, "request_id": request_id}
        (self.root / "receipt.json").write_text(json.dumps(receipt))
        with mcp_session(BRIDGE, self.runtime_env) as session:
            session.call("bbx_submit", repo=str(self.root), branch="feat/batch", request_id=request_id)
            result = session.receive()["result"]
        self.assertTrue(result["isError"])
        text = result["content"][0]["text"]
        self.assertLessEqual(len(text.encode()), bbx_mcp._OUTPUT_LIMIT)
        data = json.loads(text)
        self.assertFalse(data["ok"])
        self.assertTrue(data["evidence_incomplete"])
        self.assertEqual(data["request_id"], request_id)
        self.assertNotIn("tickets", data)

    def test_receipt_only_request_id_must_fit_with_incomplete_evidence_flags(self):
        with mcp_session(BRIDGE, self.runtime_env) as session:
            for room, fits in ((256, True), (32, False)):
                with self.subTest(room=room):
                    request_id = "x" * (bbx_mcp._OUTPUT_LIMIT - room)
                    receipt = {"ok": True, "request_id": request_id, "branch": "feat/" + "b" * 512}
                    (self.root / "receipt.json").write_text(json.dumps(receipt))
                    session.call("bbx_wait", repo=str(self.root), branch="feat/batch")
                    result = session.receive()["result"]
                    self.assertTrue(result["isError"])
                    text = result["content"][0]["text"]
                    self.assertLessEqual(len(text.encode()), bbx_mcp._OUTPUT_LIMIT)
                    data = json.loads(text)
                    self.assertTrue(data["truncated"])
                    self.assertTrue(data["evidence_incomplete"])
                    self.assertFalse(data["ok"])
                    if fits:
                        self.assertEqual(data["request_id"], request_id)
                    else:
                        self.assertNotIn("request_id", data)

    def test_output_capture_is_bounded_for_both_streams(self):
        with mcp_session(BRIDGE, self.runtime_env) as session:
            session.call("bbx_exec", repo=str(self.root), prompt_text="huge")
            result = session.receive()["result"]
            self.assertTrue(result["isError"])
            failure = json.loads(result["content"][0]["text"])
            captured, notice = failure["output"].splitlines()
            self.assertEqual(failure["exit_code"], 19)
            self.assertTrue(failure["evidence_incomplete"])
            self.assertEqual(len(captured), 1_048_576)
            self.assertIn("stdout truncated", notice)
        captured, notice = "".join(session.diagnostics).splitlines()
        self.assertEqual(len(captured), 1_048_576)
        self.assertIn("stderr truncated", notice)
