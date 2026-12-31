"""Stdio protocol and subprocess lifecycle tests for the BBX MCP bridge."""

from contextlib import chdir, redirect_stdout
from io import StringIO
import fcntl
import json
import os
from pathlib import Path
import shutil
import signal
import sys
from tempfile import TemporaryDirectory
from threading import Event
from time import monotonic, sleep
import unittest
from unittest.mock import Mock, patch

from assembly import bbx_cli, bbx_mcp, egress
from contracts.cli.cli_contract import CLI_CONTRACT_VERSION, OUTPUT_FAMILIES, RECEIPT_SPECS, derive_mcp_timeouts
from contracts.primitives.text_budget import clip_utf8
from contracts.ports.worktree_contract import STATUS_RUNS_LIMIT
from tests.assembly._assembly_test_base import BRIDGE, REPO_ROOT, RuntimeTestBase, fake_runtime
from tests.assembly.fixtures import init_repo, mcp_session


CHILD_CLEANUP_TIMEOUT_SEC = bbx_mcp.MCP_CHILD_TERM_GRACE_SEC + 2


class BridgeShutdownTests(unittest.TestCase):
    def test_overlong_frame_drains_to_next_line_before_dispatch(self):
        bridge = bbx_mcp._Bridge()
        chunks = [b"x" * 70, b'{}\n{"jsonrpc":"2.0","method":"ping","id":7}\n', b""]
        with (patch.object(bbx_mcp, "_FRAME_LIMIT", 64),
              patch.object(bbx_mcp.select, "select"),
              patch.object(bbx_mcp.os, "read", side_effect=chunks),
              patch.object(bbx_mcp, "record_rejection", return_value="event"),
              patch.object(bridge, "_send") as send):
            bbx_mcp._serve(bridge)
        error, ping = send.call_args_list
        self.assertEqual(error.args[0]["error"]["data"]["preflight_event_id"], "event")
        self.assertEqual(ping.args[0]["id"], 7)

    def test_probe_and_call_share_the_derived_pool_and_verification_deadline(self):
        bridge = bbx_mcp._Bridge()
        cancelled = Event()
        params = {"name": "bbx_status", "arguments": {"repo": str(REPO_ROOT)}}
        with (patch.object(bbx_mcp, "monotonic", side_effect=[100, 105]),
              patch.object(bbx_mcp, "_runtime_bin", return_value=BRIDGE),
              patch.object(bbx_mcp, "_read_contract_version", return_value=None),
              patch.object(bbx_mcp, "_capture") as capture):
            capture.side_effect = [(0, json.dumps({"contract_version": CLI_CONTRACT_VERSION}), ""),
                                   (0, '{"ok":true}', "")]
            result = bridge._call(params, cancelled)
        self.assertFalse(result["isError"])
        probe, call = capture.call_args_list
        deadline = 100 + derive_mcp_timeouts()[0]
        self.assertEqual(probe.args[1], ["status", "--probe"])
        self.assertEqual(probe.args[-2:], (cancelled, deadline))
        self.assertEqual(call.args[-2:], (cancelled, deadline))

    def test_capture_preserves_utf8_diagnostic_edges_and_exact_omission_counts(self):
        diagnostic = "开头\n" + "诊断\n" * 50000 + "结尾"
        script = 'import sys; sys.stderr.write(sys.stdin.read()); print("{}")'
        with patch.object(bbx_mcp, "_OUTPUT_LIMIT", 257):
            code, output, stderr = bbx_mcp._capture(
                Path(sys.executable), ["-B", "-c", script], diagnostic, Event(), monotonic() + 5,
            )
        self.assertEqual((code, output), (0, "{}\n"))
        self.assertEqual(stderr, clip_utf8(diagnostic, 257))

    def test_only_nonempty_contract_versions_are_cached(self):
        bridge = bbx_mcp._Bridge()
        with (patch.object(bbx_mcp, "_read_contract_version", return_value=None),
              patch.object(bbx_mcp, "_capture") as probe):
            probe.return_value = (1, "{}", "")
            self.assertIsNone(bridge._runtime_version(BRIDGE, Event(), 10))
            for invalid in (14, "", "  "):
                with self.subTest(version=invalid):
                    probe.return_value = (0, json.dumps({"contract_version": invalid}), "")
                    self.assertIsNone(bridge._runtime_version(BRIDGE, Event(), 10))
            probe.return_value = (0, json.dumps({"contract_version": CLI_CONTRACT_VERSION}), "")
            self.assertEqual(bridge._runtime_version(BRIDGE, Event(), 10), CLI_CONTRACT_VERSION)
            probe.reset_mock()
            self.assertEqual(bridge._runtime_version(BRIDGE, Event(), 10), CLI_CONTRACT_VERSION)
            probe.assert_not_called()

    def test_broken_output_stops_reader(self):
        bridge = bbx_mcp._Bridge()
        with patch.object(egress, "emit_mcp_frame", side_effect=BrokenPipeError) as emit:
            bridge._send({"id": 1})
            bridge._send({"id": 2})
        emit.assert_called_once_with({"id": 1})
        self.assertTrue(bridge.stopping.is_set())

    def test_projected_frames_pass_through_unchanged(self):
        cases = (
            ("status", {"branches": [], "proxy_ok": False}, {"metrics": {}}),
            ("branch", {"branch": "feat/a", "instance_id": "i"}, {"reviews": [1]}),
            ("wait", {"state": "ABSORBED", "lease_id": "l"}, {"verify": {"ok": True}}),
            ("exec", {"out": "result.txt"}, {"raw_text": "正文", "summary": "正文"}),
            ("error", {"code": "INVALID_ARGUMENTS", "error": "参数错误"}, {"internal": 1}),
        )
        self.assertEqual(tuple(RECEIPT_SPECS[c].family for c, _, _ in cases), OUTPUT_FAMILIES)
        for command, public, private in cases:
            with self.subTest(command=command), redirect_stdout(StringIO()) as stream:
                failed = command == "error"
                code = 7 if failed else 0
                payload = {"ok": not failed, **public, **private}
                self.assertTrue(egress.emit_cli_receipt(payload, "mcp", command=command, exit_code=code))
                frame = stream.getvalue()
                expected = {"ok": not failed, **public}
                if failed:
                    expected["exit_code"] = code
                self.assertEqual(json.loads(frame), expected)
                self.assertTrue(frame.endswith("\n"))
                result = bbx_mcp._output_result(code, frame, None)
                self.assertIs(result["isError"], failed)
                self.assertEqual(result["content"][0]["text"], frame)

    def test_review_gate_exit_preserves_diagnostics(self):
        rt = Mock()
        outcome = rt.review.run_review.return_value
        for raw, expected in ((-9, 247), (256, 1), (-256, 1)):
            receipt = {
                "ok": False, "reason": "REVIEW_GATE_FAILED", "exit_code": raw,
                "repo_head_sha": "a" * 40, "instance_id": "i",
                "gate_result": {"exit_code": raw, "reason": "failed"},
                "child_attribution": {"status": "matched"},
            }
            outcome.exit_code = raw
            outcome.to_dict.return_value = receipt.copy()
            with (self.subTest(raw=raw), redirect_stdout(StringIO()) as stream,
                  patch.object(bbx_cli, "consume_output_profile", return_value="mcp"),
                  patch.object(bbx_cli, "occ_writer"),
                  patch.object(bbx_cli, "safe_append_event", return_value=None)):
                code = bbx_cli.main(["review", str(REPO_ROOT), "--branch", "feat/a"], container=rt)
                self.assertEqual(code, expected)
                frame = stream.getvalue()
                result = bbx_mcp._output_result(code, frame, None)
                self.assertTrue(result["isError"])
                self.assertEqual(result["content"][0]["text"], frame)
                self.assertEqual(json.loads(frame), {**receipt, "exit_code": expected})

    def test_exit_mismatch_uses_error_projection_and_request_identity(self):
        frame = '{"ok":true,"exit_code":3,"request_id":"spoof","metrics":42}'
        result = bbx_mcp._output_result(7, frame, "req")
        self.assertTrue(result["isError"])
        self.assertEqual(result["content"][0]["text"], egress.encode_mcp_error({
            "ok": False, "exit_code": 7, "request_id": "req",
        }))

    def test_full_worker_set_rejects_before_start(self):
        bridge = bbx_mcp._Bridge()
        bridge._workers.add(Mock())
        with (patch.object(bbx_mcp, "_MAX_CALLS", 1), patch.object(bridge, "_send") as send,
              patch.object(bbx_mcp, "record_rejection", return_value="event")):
            bridge.receive({"jsonrpc": "2.0", "id": 2, "method": "tools/call"})
        result = send.call_args.args[0]["result"]
        self.assertTrue(result["isError"])
        self.assertEqual(json.loads(result["content"][0]["text"])["preflight_event_id"], "event")
        self.assertFalse(bridge._active)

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


class DelegationStatusTests(RuntimeTestBase):
    def test_cli_and_mcp_preserve_full_delegation_write_scope(self):
        repo = self.tmp / "repo"
        self.init_repo(repo)
        env = {"HOME": str(self.home), "PATH": os.environ.get("PATH", os.defpath), "TMPDIR": str(self.tmp)}
        scope = ("界" * 254 + "/") * 16 + "界" * 15 + "🌿"
        branch = "feat/plan"
        with patch.dict(os.environ, env, clear=True):
            self._local_bbx(self.runtime, "branch", str(repo), "--branch", branch,
                            "--goal", "Plan", "--gate", "test -f README.md")
            self._local_bbx(self.runtime, "delegate", str(repo), "--action", "open", "--branch", branch,
                            "--deputy-id", "one", "--allow", scope, "--goal", "Deliver", "--gate", "test -f README.md")
            cli = self._local_bbx(self.runtime, "status", str(repo))
        with mcp_session(BRIDGE, env) as session:
            session.call("bbx_status", repo=str(repo), branch=branch)
            result = session.receive()["result"]
        self.assertFalse(result["isError"], result)
        mcp = json.loads(result["content"][0]["text"])
        self.assertEqual([row["branch"] for row in mcp["branches"]], [branch])
        for source, status in (("cli", cli), ("mcp", mcp)):
            with self.subTest(source=source):
                self.assertIs(status["ok"], True)
                parent = next(row for row in status["branches"] if row["branch"] == branch)
                self.assertEqual(parent["delegations"][0]["write_scope"], [scope])


class StdioMcpTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        scratch = cls.enterClassContext(TemporaryDirectory(prefix="bbx-mcp-runtime-"))
        cls.default_runtime = fake_runtime(Path(scratch).resolve(), "a")

    def setUp(self):
        scratch = TemporaryDirectory(prefix="bbx-mcp-")
        self.addCleanup(scratch.cleanup)
        self.root = Path(scratch.name).resolve()
        self.env = {**os.environ, "BBX_TEST_MARKERS": str(self.root), "BBX_LOG_DIR": str(self.root / "logs")}
        self.releases = self.root / "custom-releases"
        self.runtime_env = {**self.env, "BBX_RUNTIME_BIN": str(self.default_runtime)}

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

    def test_consult_binds_only_the_declared_default_to_the_launch_directory(self):
        env = {**self.runtime_env, "PWD": str(self.default_runtime.parent)}
        with chdir(self.root), mcp_session(BRIDGE, env) as session:
            for args in ({}, {"repo": "."}):
                session.call("bbx_consult", prompt_text="inspect", **args)
                result = session.receive()["result"]
                self.assertFalse(result["isError"], result)
                self.assertEqual(json.loads(result["content"][0]["text"])["argv"],
                                 ["consult", "--prompt-text=inspect", "--", str(self.root)])
            for args in ({"repo": "relative"}, {"workspace": "/other"}, {"cwd": "/other"}):
                session.call("bbx_consult", prompt_text="inspect", **args)
                result = session.receive()["result"]
                self.assertTrue(result["isError"], result)
                self.assertEqual(json.loads(result["content"][0]["text"])["code"], "INVALID_ARGUMENTS")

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
            self.assertEqual(len(listed["result"]["tools"]), 15)
            self.assertEqual({tool["name"] for tool in listed["result"]["tools"]}, {
                "bbx_branch", "bbx_delegate", "bbx_submit", "bbx_wait", "bbx_abort", "bbx_review", "bbx_exec", "bbx_consult", "bbx_merge_main", "bbx_status",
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

            session.call("bbx_consult", 5, repo=repo, prompt_text=prompt)
            data = json.loads(session.receive()["result"]["content"][0]["text"])
            self.assertEqual(data["argv"], ["consult", f"--prompt-text={prompt}", "--", repo])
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

    def test_repository_status_only_returns_large_history_on_request(self):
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
            current = json.loads(result["content"][0]["text"])
            self.assertEqual(current["branches"], [])
            self.assertTrue({"runs", "merges", "total_runs", "total_merges"}.isdisjoint(current))
            session.call("bbx_status", repo=str(repo), history=True)
            result = session.receive()["result"]
        self.assertFalse(result["isError"], result)
        status = json.loads(result["content"][0]["text"])
        self.assertFalse(status.get("truncated", False))
        self.assertEqual((status["total_runs"], status["total_merges"]), (count, count))
        self.assertEqual((len(status["runs"]), len(status["merges"])), (STATUS_RUNS_LIMIT, STATUS_RUNS_LIMIT))
        self.assertTrue(all({"manifest", "slices"}.isdisjoint(run) for run in status["runs"]))
        self.assertTrue(all("slice_dispositions" not in merge for merge in status["merges"]))

    def test_hot_swap_checks_new_contract_and_recovers_after_rollback(self):
        for bridge, runtime in (("13.0", CLI_CONTRACT_VERSION), (CLI_CONTRACT_VERSION, "13.0")):
            with self.subTest(bridge=bridge, runtime=runtime):
                self._check_hot_swap(bridge, runtime)

    def _install_bridge(self, initial):
        entry = initial.parents[1] / "assembly" / "bbx_mcp.py"
        for policy in ("model-policy.json", "guard-policy.json", "review-policy.json"):
            shutil.copy2(REPO_ROOT / policy, initial.parents[1])
        for package in ("vocab", "contracts", "assembly", "boxes"):
            shutil.copytree(
                REPO_ROOT / package,
                initial.parents[1] / package,
                dirs_exist_ok=True,
                ignore=shutil.ignore_patterns("__pycache__", "*.pyc"),
            )
        return entry

    def test_handover_preserves_batch_protocol_and_pipelined_frames(self):
        env = self.env.copy()
        env.pop("BBX_RUNTIME_BIN", None)
        initial, legacy, current = (fake_runtime(self.releases, tag) for tag in "abc")
        entry = self._install_bridge(initial)
        old = legacy.parents[1] / "assembly/bbx_mcp.py"
        old.parent.mkdir()
        old.write_text("raise SystemExit('no protocol handover')\n")
        new = self._install_bridge(current)
        marker = self.root / "started"
        new.write_text(new.read_text().replace(
            "    args = parser.parse_args()", f"    Path({str(marker)!r}).touch()\n    args = parser.parse_args()",
        ))
        self.use_snapshot(initial)
        with mcp_session(entry, env) as session:
            session.send("initialize", request_id=1, protocolVersion="2025-03-26")
            self.assertEqual(session.receive()["result"]["protocolVersion"], "2025-03-26")
            self.use_snapshot(legacy)
            session.send("ping", request_id=2)
            self.assertEqual(session.receive()["id"], 2)
            self.use_snapshot(current)
            frames = [[{"jsonrpc": "2.0", "id": i, "method": "ping"}] for i in range(3, 6)]
            session.proc.stdin.write("".join(json.dumps(frame) + "\n" for frame in frames))
            session.proc.stdin.flush()
            self.assertEqual([session.receive()[0]["id"] for _ in frames], [3, 4, 5])
            self.assertTrue(marker.is_file())
            session.call("bbx_consult", 6, prompt_text="inspect")
            data = json.loads(session.receive()["result"]["content"][0]["text"])
            self.assertEqual(data["argv"], ["consult", "--prompt-text=inspect", "--", str(Path.cwd())])

    def test_handover_waits_for_response_workers_and_tolerates_exec_failure(self):
        initial, current = (fake_runtime(self.releases, tag) for tag in "ab")
        self._install_bridge(current)
        self.use_snapshot(current)
        bridge = bbx_mcp._Bridge()
        with (patch.object(bbx_mcp, "_ROOT", initial.parents[1]),
              patch.object(bbx_mcp, "resolve_runtime_bin_override", return_value=None),
              patch.object(egress, "flush_stdio") as flush,
              patch.object(bbx_mcp.os, "execv", side_effect=OSError) as execute):
            bridge._workers.add(Mock())
            bbx_mcp._try_handover(bridge)
            execute.assert_not_called()
            flush.assert_not_called()
            bridge._workers.clear()
            bbx_mcp._try_handover(bridge)
            flush.assert_called_once_with()
            execute.assert_called_once()

    def test_output_backpressure_does_not_block_next_frame(self):
        bridge = bbx_mcp._Bridge()
        # The call leaves _active before its worker finishes writing the response.
        bridge._workers.add(Mock())
        frame = {"jsonrpc": "2.0", "method": "notifications/initialized"}
        chunks = [json.dumps(frame).encode() + b"\n", b""]
        with (patch.object(bbx_mcp.sys, "argv", ["bbx-mcp"]),
              patch.object(bbx_mcp, "_Bridge", return_value=bridge),
              patch.object(bbx_mcp, "_is_installed_runtime", return_value=True),
              patch.object(bbx_mcp, "resolve_runtime_bin_override", return_value=None),
              patch.object(bbx_mcp.select, "select"),
              patch.object(bbx_mcp.os, "read", side_effect=chunks),
              patch.object(bridge, "_write_lock") as busy,
              patch.object(bridge, "receive", wraps=bridge.receive) as receive):
            busy.__enter__.side_effect = AssertionError("reader waited for blocked stdout")
            self.assertEqual(bbx_mcp.main(), 0)
        receive.assert_called_once_with(frame)

    def test_partial_frame_defers_handover_until_next_read_boundary(self):
        chunks = [b'{"jsonrpc":"2.0",', b'"method":"ping","id":1}\n', b'']
        with (patch.object(bbx_mcp.sys, "argv", ["bbx-mcp"]),
              patch.object(bbx_mcp.select, "select"),
              patch.object(bbx_mcp.os, "read", side_effect=chunks),
              patch.object(bbx_mcp, "_try_handover") as handover,
              patch.object(bbx_mcp._Bridge, "_send") as send):
            self.assertEqual(bbx_mcp.main(), 0)
        self.assertEqual(handover.call_count, 2)
        send.assert_called_once_with({"jsonrpc": "2.0", "id": 1, "result": {}})

    def test_installed_bridge_anchors_relative_overrides_and_follows_bin_symlink(self):
        initial = fake_runtime(self.releases, "a")
        entry = self._install_bridge(initial)
        plugin = initial.parents[1]
        override = plugin / "bin/override"
        env = {**self.env, "BBX_RUNTIME_BIN": "bin/override", "BBX_CONFIG_DIR": "cfg", "BBX_LOG_DIR": "logs",
               "CODEX_HOME": "native", "CODEX_BIN": "bin/override"}
        with chdir(plugin), mcp_session(entry, env) as session:
            session.call("bbx_consult", prompt_text="inspect")
            rejected = session.receive()["result"]
            self.assertTrue(rejected["isError"], rejected)
            self.assertIn("workspace", rejected["content"][0]["text"])
            for index, tag in enumerate(("b", "c"), 1):
                target = fake_runtime(self.releases, tag)
                target.write_text(
                    "import os, json\n"
                    "paths = [__file__, os.getcwd(), os.environ['BBX_CONFIG_DIR'], os.environ['BBX_LOG_DIR']]\n"
                    "paths.extend([os.environ['CODEX_HOME'], os.path.realpath(os.environ['CODEX_BIN'])])\n"
                    "print(json.dumps({'ok': True, 'paths': paths}))\n",
                    encoding="utf-8",
                )
                override.unlink(missing_ok=True)
                override.symlink_to(target)
                session.call("bbx_status", index)
                result = session.receive()["result"]
                self.assertFalse(result["isError"], result)
                self.assertEqual(json.loads(result["content"][0]["text"])["paths"], [
                    str(target), str(self.releases), str(plugin / "cfg"), str(plugin / "logs"),
                    str(plugin / "native"), str(target),
                ])

    def _check_hot_swap(self, bridge, runtime):
        env = self.env.copy()
        env.pop("BBX_RUNTIME_BIN", None)
        self.releases = self.root / bridge
        initial = fake_runtime(self.releases, "a", version=bridge)
        incompatible = fake_runtime(self.releases, "b", version=runtime)
        compatible = fake_runtime(self.releases, "c", version=bridge)
        self.use_snapshot(initial)
        entry = self._install_bridge(initial)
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
                    rejection = json.loads(text)
                    self.assertEqual(rejection["code"], "MCP_CONTRACT_MISMATCH")
                    self.assertIn(f"contract version changed (bridge {bridge}, runtime {runtime})", rejection["error"])
                    self.assertIn("Reconnect MCP", rejection["error"])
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

    def test_exact_limit_and_poisoned_oversize_frame(self):
        request_id = '重放"\\' * 2048
        raw = b'{"ok":true,"request_id":"spoof","tickets":[]}'
        frame = raw.ljust(bbx_mcp._OUTPUT_LIMIT)
        with mcp_session(BRIDGE, self.runtime_env) as session:
            path = self.root / "receipt.json"
            path.write_bytes(frame)
            session.call("bbx_status")
            result = session.receive()["result"]
            self.assertFalse(result["isError"])
            self.assertEqual(result["content"][0]["text"].encode(), frame)
            path.write_bytes(frame + b" ")
            session.call("bbx_submit", repo=str(self.root), branch="feat/batch", request_id=request_id)
            result = session.receive()["result"]
            self.assertTrue(result["isError"])
            text = result["content"][0]["text"]
            self.assertLessEqual(len(text.encode()), bbx_mcp._OUTPUT_LIMIT)
            self.assertEqual(json.loads(text), {
                "ok": False, "code": "MCP_OUTPUT_LIMIT_EXCEEDED", "evidence_incomplete": True,
                "request_id": request_id,
            })

    def test_public_receipt_requires_explicit_success_and_complete_evidence(self):
        with mcp_session(BRIDGE, self.runtime_env) as session:
            for receipt, code, failed in (
                ({}, 0, True),
                ({"ok": None}, 0, True),
                ({"ok": "true"}, 0, True),
                ({"ok": 1}, 0, True),
                ({"ok": False}, 0, True),
                ({"ok": True, "evidence_incomplete": True}, 0, True),
                ({"ok": True, "exit_code": 19}, 0, True),
                ({"ok": True, "exit_code": 7}, 7, True),
                ({"ok": True}, 0, False),
                ({"ok": True, "evidence_incomplete": False}, 0, False),
                ({"ok": True, "evidence_incomplete": 1}, 0, False),
            ):
                with self.subTest(receipt=receipt, code=code):
                    (self.root / "receipt.json").write_text(json.dumps(receipt))
                    session.call("bbx_status", stats=bool(code))
                    result = session.receive()["result"]
                    self.assertIs(result["isError"], failed)
                    self.assertEqual(json.loads(result["content"][0]["text"]), receipt)

    def test_plain_error_budget_includes_escaping_and_envelope(self):
        with mcp_session(BRIDGE, self.runtime_env) as session:
            (self.root / "receipt.json").write_bytes(b"head" + b"\x00" * (bbx_mcp._OUTPUT_LIMIT - 8) + b"tail")
            session.call("bbx_status", stats=True)
            result = session.receive()["result"]
            self.assertTrue(result["isError"])
            text = result["content"][0]["text"]
            self.assertLessEqual(len(text.encode()), bbx_mcp._OUTPUT_LIMIT)
            failure = json.loads(text)
            self.assertEqual(failure["exit_code"], 7)
            self.assertTrue(failure["evidence_incomplete"])
            self.assertRegex(failure["output"], r"(?s)^head.*elided.*tail$")

    def test_output_capture_is_bounded_for_both_streams(self):
        with mcp_session(BRIDGE, self.runtime_env) as session:
            session.call("bbx_exec", repo=str(self.root), prompt_text="huge")
            result = session.receive()["result"]
            self.assertTrue(result["isError"])
            failure = json.loads(result["content"][0]["text"])
            self.assertEqual(failure["code"], "MCP_OUTPUT_LIMIT_EXCEEDED")
            self.assertNotIn("output", failure)
            session.call("bbx_exec", repo=str(self.root), prompt_text="diagnostic")
            self.assertTrue(session.receive()["result"]["isError"])
        captured = "".join(session.diagnostics).rstrip("\n")
        self.assertLessEqual(len(captured.encode()), bbx_mcp._OUTPUT_LIMIT)
        self.assertRegex(captured, r"^y+\n\[.*elided.*\]\ny+$")
