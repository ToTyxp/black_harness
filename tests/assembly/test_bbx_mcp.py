"""Stdio tests for the exported BBX MCP bridge."""

import fcntl
import json
import os
from pathlib import Path
import signal
from tempfile import TemporaryDirectory
from time import monotonic, sleep
import unittest

from contracts.cli_contract import CLI_CONTRACT_VERSION
from tests.assembly.fixtures import mcp_session

REPO_ROOT = Path(__file__).resolve().parents[2]
BRIDGE = REPO_ROOT / "assembly" / "bbx_mcp.py"


class StdioMcpTests(unittest.TestCase):
    def setUp(self):
        scratch = TemporaryDirectory(prefix="bbx-mcp-")
        self.addCleanup(scratch.cleanup)
        self.root = Path(scratch.name).resolve()
        self.env = {**os.environ}
        self.marker = self.root / "pid"
        self.grandchild = self.root / "grandchild"
        self.env["BBX_TEST_PID_FILE"] = str(self.marker)
        self.env["BBX_TEST_GRANDCHILD_FILE"] = str(self.grandchild)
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
import signal
import subprocess
import sys
import time

argv = sys.argv[1:]
if "--prompt-text=long" in argv or "--prompt-text=long-stubborn" in argv:
    if "--prompt-text=long-stubborn" in argv:
        signal.signal(signal.SIGTERM, signal.SIG_IGN)
    subprocess.Popen([sys.executable, "-B", "-c", """
import fcntl, os, signal, time
signal.signal(signal.SIGTERM, signal.SIG_IGN)
with open(os.environ['BBX_TEST_GRANDCHILD_FILE'], 'w') as marker:
    fcntl.flock(marker, fcntl.LOCK_EX)
    marker.write(str(os.getpid()))
    marker.flush()
    time.sleep(60)
"""])
    Path(os.environ["BBX_TEST_PID_FILE"]).write_text(str(os.getpid()))
    time.sleep(60)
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

    def wait_for_processes(self):
        deadline = monotonic() + 4
        while monotonic() < deadline:
            try:
                pids = [int(file.read_text(encoding="utf-8")) for file in (self.marker, self.grandchild)]
            except (FileNotFoundError, ValueError):
                sleep(0.02)
                continue
            for pid in pids:
                self.addCleanup(self.kill_if_running, pid)
            return pids[0]
        self.fail("The CLI and grandchild did not start")

    @staticmethod
    def kill_if_running(pid):
        try:
            os.kill(pid, signal.SIGKILL)
        except ProcessLookupError:
            pass

    def assert_processes_stopped(self, pid):
        with self.assertRaises(ProcessLookupError):
            os.kill(pid, 0)
        # The exit releases the lock even if the grandchild still awaits reaping.
        deadline = monotonic() + 1
        with self.grandchild.open() as marker:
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
            self.assertEqual({tool["name"] for tool in listed["result"]["tools"]}, {
                "bbx_work", "bbx_exec", "bbx_merge_main", "bbx_status",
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

    def test_ping_busy_cancellation_and_slot_reuse(self):
        target = self.fake_runtime("a")
        env = {**self.env, "BBX_RUNTIME_BIN": str(target)}
        with mcp_session(BRIDGE, env) as session:
            session.call("bbx_exec", "long", repo=str(self.root), prompt_text="long")
            pid = self.wait_for_processes()
            session.send("notifications/cancelled", requestId="different")
            session.send("tools/list", request_id="list")
            self.assertEqual(session.receive(timeout=2)["id"], "list")
            session.send("ping", request_id="ping")
            self.assertEqual(session.receive(timeout=2), {"jsonrpc": "2.0", "id": "ping", "result": {}})
            session.call("bbx_status", "busy")
            busy = session.receive(timeout=2)
            self.assertEqual(busy["id"], "busy")
            self.assertTrue(busy["result"]["isError"])
            session.send("notifications/cancelled", requestId="long")
            done = session.receive(timeout=5)
            self.assertEqual(done["id"], "long")
            self.assertTrue(done["result"]["isError"])
            self.assertIn("cancelled", done["result"]["content"][0]["text"])
            self.assert_processes_stopped(pid)
            session.call("bbx_status", "next")
            self.assertFalse(session.receive()["result"]["isError"])

    def test_stdin_eof_cancels_active_call_and_terminates_process_group(self):
        target = self.fake_runtime("a")
        with mcp_session(BRIDGE, {**self.env, "BBX_RUNTIME_BIN": str(target)}) as session:
            session.call("bbx_exec", repo=str(self.root), prompt_text="long-stubborn")
            pid = self.wait_for_processes()
            session.proc.stdin.close()
            self.assertEqual(session.proc.wait(timeout=5), 0)
            self.assert_processes_stopped(pid)

    def test_expired_call_terminates_child_and_releases_slot(self):
        target = self.fake_runtime("a")
        entry = self.root / "short_timeout.py"
        entry.write_text(
            f"import sys\nsys.path.insert(0, {str(REPO_ROOT)!r})\n"
            "from assembly import bbx_mcp\nbbx_mcp._TIMEOUT_SECONDS = 2\n"
            "raise SystemExit(bbx_mcp.main())\n",
            encoding="utf-8",
        )
        with mcp_session(entry, {**self.env, "BBX_RUNTIME_BIN": str(target)}) as session:
            session.call("bbx_exec", repo=str(self.root), prompt_text="long")
            pid = self.wait_for_processes()
            result = session.receive(timeout=6)["result"]
            self.assertTrue(result["isError"])
            self.assertIn("timed out", result["content"][0]["text"])
            self.assert_processes_stopped(pid)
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
        (initial.parents[1] / "contracts" / "cli_contract.py").write_bytes(
            (REPO_ROOT / "contracts" / "cli_contract.py").read_bytes()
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
