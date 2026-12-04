"""Stdio tests for the exported BBX MCP bridge."""

import json
import os
from pathlib import Path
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
        self.env["BBX_TEST_PID_FILE"] = str(self.marker)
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
import sys
import time

argv = sys.argv[1:]
if "--prompt-text=long" in argv:
    signal.signal(signal.SIGTERM, signal.SIG_IGN)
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
            deadline = monotonic() + 5
            while not self.marker.is_file() and monotonic() < deadline:
                sleep(0.02)
            pid = int(self.marker.read_text(encoding="utf-8"))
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
            with self.assertRaises(ProcessLookupError):
                os.kill(pid, 0)
            session.call("bbx_status", "next")
            self.assertFalse(session.receive()["result"]["isError"])

    def test_expired_call_terminates_child_and_releases_slot(self):
        target = self.fake_runtime("a")
        entry = self.root / "short_timeout.py"
        entry.write_text(
            f"import sys\nsys.path.insert(0, {str(REPO_ROOT)!r})\n"
            "from assembly import bbx_mcp\nbbx_mcp._TIMEOUT_SECONDS = 0.5\n"
            "raise SystemExit(bbx_mcp.main())\n",
            encoding="utf-8",
        )
        with mcp_session(entry, {**self.env, "BBX_RUNTIME_BIN": str(target)}) as session:
            session.call("bbx_exec", repo=str(self.root), prompt_text="long")
            result = session.receive(timeout=6)["result"]
            self.assertTrue(result["isError"])
            self.assertIn("timed out", result["content"][0]["text"])
            with self.assertRaises(ProcessLookupError):
                os.kill(int(self.marker.read_text(encoding="utf-8")), 0)
            session.call("bbx_status", 2)
            self.assertFalse(session.receive()["result"]["isError"])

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
